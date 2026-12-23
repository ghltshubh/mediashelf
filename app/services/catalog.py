"""Catalog sync: TMDB popular movies/TV + per-title watch-provider availability.

Runs on TMDB-key save, on boot (if a key exists), and nightly via APScheduler.
Auto-adds any provider TMDB reports for the user's country that isn't already
in the Service table (Appendix A rule).
"""

import asyncio
import json
import logging
import re
import urllib.parse
from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app import pricing, settings_store
from app.models import Availability, MediaItem, Service, UserSub
from app.providers.tmdb import IMAGE_BASE, TMDBClient, TMDBError, poster_url

logger = logging.getLogger(__name__)

DEFAULT_SYNC_PAGES = 5   # pages × 20 titles per media type; user-configurable
MAX_SYNC_PAGES = 25      # 500 titles per type — plenty for a household shelf
_PROVIDER_CONCURRENCY = 4

# Map TMDB provider names to seeded service keys where naming differs, and fold
# tier variants ("Standard with Ads", "Premium") into the parent service — one
# checklist entry per brand. Add-on channels (e.g. "Max Amazon Channel") are NOT
# folded: they're separate purchases.
_TMDB_NAME_OVERRIDES = {
    "amazon prime video": "prime_video",
    "amazon prime video with ads": "prime_video",
    "amazon video": "prime_video",
    "netflix standard with ads": "netflix",
    "netflix kids": "netflix",
    "google play movies": "youtube",
    "youtube premium": "youtube",
    "youtube free": "youtube",
    "hbo max": "max",
    "paramount+ with showtime": "paramount_plus",
    "paramount plus": "paramount_plus",
    "paramount+": "paramount_plus",
    "paramount plus premium": "paramount_plus",
    "peacock premium": "peacock",
    "peacock premium plus": "peacock",
    "hulu (no ads)": "hulu",
    "tubi tv": "tubi",
    "apple tv+": "apple_tv_plus",
    "apple tv plus": "apple_tv_plus",
    "the roku channel": "roku_channel",
    "the criterion channel": "criterion",
    "curiositystream": "curiosity_stream",
    "hotstar": "jiohotstar",
    "jiocinema": "jiohotstar",
}

# error_kind: "auth" (key rejected → fix in Settings → Keys) vs "network" (retry quietly).
sync_state: dict = {"status": "idle", "detail": None, "last_completed": None, "error_kind": None}

# Subscription-tier variants fold into the parent brand generically.
_TIER_SUFFIX_RE = re.compile(
    r"\s+(free with ads|standard with ads|basic with ads|with ads|"
    r"premium plus|premium|standard|basic|kids)$", re.IGNORECASE)

# Add-on channel storefronts ("X Amazon Channel" / "Amazon X Channel") are
# separate purchases — kept, but flagged so the UI groups them out of the main
# checklist. "The Roku Channel" is a service brand, not a storefront listing.
_CHANNEL_RE = re.compile(r"\b(amazon|apple tv|roku)\b.*\bchannel$", re.IGNORECASE)
_CHANNEL_BRAND_EXCEPTIONS = {"the roku channel", "roku channel"}


# Major video services that support watchlist import via the local companion
# tool — featured alongside Tier 1/2 connectors, above the deep-link long tail.
WATCHLIST_SERVICES = {
    "netflix", "prime_video", "disney_plus", "hulu", "max", "paramount_plus",
    "peacock", "apple_tv_plus", "crunchyroll", "tubi",
}


# OAuth connectors with a live Accounts card today (M3). Others (Deezer, Tidal,
# SoundCloud…) are catalog-capable but their connectors land in M8, so they sit
# in the long tail until then — "featured" means an action is available NOW.
CONNECTOR_KEYS = {"spotify", "youtube", "youtube_music", "apple_music"}

# Titles you added yourself, kept apart from imported "watchlist" rows on
# purpose: the companion tool's import is a full-state sync that deletes
# anything the source list no longer has, and it must never reach your own.
WATCHLIST_MANUAL = "watchlist_manual"


def service_integration(key: str, tier: int, capabilities: dict) -> tuple[bool, str, str]:
    """(featured, short-label, kind). kind ∈ connector | watchlist | basic —
    drives which setup affordance the tile links to."""
    if key in CONNECTOR_KEYS:
        return True, "library & playback", "connector"
    if key in WATCHLIST_SERVICES:
        return True, "watchlist import", "watchlist"
    return False, "browse & link", "basic"


def is_channel_name(name: str) -> bool:
    clean = name.strip().lower()
    if clean in _CHANNEL_BRAND_EXCEPTIONS:
        return False
    return bool(_CHANNEL_RE.search(clean))


def resolve_alias_key(name: str, known_keys: set[str]) -> str | None:
    """Map a TMDB provider name to an existing service key: explicit override,
    else tier-suffix-stripped base if that base is a known service."""
    low = name.lower().strip()
    if low in _TMDB_NAME_OVERRIDES:
        return _TMDB_NAME_OVERRIDES[low]
    stripped = _TIER_SUFFIX_RE.sub("", low).strip()
    if stripped != low:
        cand = _TMDB_NAME_OVERRIDES.get(stripped, _slugify(stripped))
        if cand in known_keys:
            return cand
    return None


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def _service_lookup(db: Session) -> tuple[dict[int, Service], dict[str, Service]]:
    services = db.scalars(select(Service)).all()
    by_tmdb_id = {s.tmdb_provider_id: s for s in services if s.tmdb_provider_id}
    by_key = {s.key: s for s in services}
    return by_tmdb_id, by_key


def _tmdb_logo(provider: dict) -> str | None:
    path = provider.get("logo_path")
    return f"{IMAGE_BASE}/w92{path}" if path else None


def _resolve_service(db: Session, provider: dict,
                     by_tmdb_id: dict[int, Service], by_key: dict[str, Service]) -> Service:
    pid = provider.get("provider_id")
    name = provider.get("provider_name", "Unknown")
    logo = _tmdb_logo(provider)
    # Only adopt a logo when the provider name IS this service (its slug == key),
    # never via an alias — else "Google Play Movies" (→ youtube) would give
    # YouTube the Google Play logo.
    if pid in by_tmdb_id:
        cached = by_tmdb_id[pid]
        if logo and not cached.logo_url and _slugify(name) == cached.key:
            cached.logo_url = logo
        return cached
    key = resolve_alias_key(name, set(by_key)) or _slugify(name)
    svc = by_key.get(key)
    if svc is None:
        svc = Service(
            key=key, name=name, kind="video", tier=3, auto_added=True,
            tmdb_provider_id=pid, logo_url=logo,  # brand-new service: name == key
            capabilities={"catalog": False, "user_library": False, "write_likes": False,
                          "write_follows": False, "playback": "deeplink"},
        )
        db.add(svc)
        db.flush()
        db.add(UserSub(service_id=svc.id, subscribed=False))
        by_key[key] = svc
    elif logo and not svc.logo_url and _slugify(name) == svc.key:
        svc.logo_url = logo
    if svc.tmdb_provider_id is None:
        svc.tmdb_provider_id = pid
    if pid is not None:
        by_tmdb_id[pid] = svc
    return svc


def _upsert_media_item(db: Session, media_type: str, r: dict, genre_map: dict[int, str]) -> MediaItem:
    item = db.scalar(select(MediaItem).where(
        MediaItem.media_type == media_type, MediaItem.tmdb_id == r["id"]))
    title = r.get("title") or r.get("name") or "Untitled"
    date = r.get("release_date") or r.get("first_air_date") or ""
    year = int(date[:4]) if len(date) >= 4 and date[:4].isdigit() else None
    fields = dict(
        title=title, year=year, overview=r.get("overview"),
        poster_path=r.get("poster_path"), backdrop_path=r.get("backdrop_path"),
        genres=[genre_map[g] for g in r.get("genre_ids", []) if g in genre_map],
        popularity=r.get("popularity", 0.0), rating=r.get("vote_average"),
    )
    if item is None:
        item = MediaItem(media_type=media_type, tmdb_id=r["id"], **fields)
        db.add(item)
        db.flush()
    else:
        for k, v in fields.items():
            setattr(item, k, v)
    return item


def _upsert_availability(db: Session, item: MediaItem, country: str,
                         country_data: dict, by_tmdb_id: dict, by_key: dict) -> None:
    existing = {(a.service_id, a.offer_type): a for a in db.scalars(
        select(Availability).where(Availability.media_item_id == item.id,
                                   Availability.country == country))}
    seen: set[tuple[int, str]] = set()
    link = country_data.get("link")
    for offer_type, tmdb_field in [("flatrate", "flatrate"), ("free", "free"),
                                   ("ads", "ads"), ("rent", "rent"), ("buy", "buy")]:
        for provider in country_data.get(tmdb_field, []) or []:
            svc = _resolve_service(db, provider, by_tmdb_id, by_key)
            sig = (svc.id, offer_type)
            if sig in seen:
                continue
            seen.add(sig)
            row = existing.get(sig)
            if row is None:
                db.add(Availability(media_item_id=item.id, service_id=svc.id,
                                    country=country, offer_type=offer_type, tmdb_link=link))
            else:
                row.tmdb_link = link
    # Remove offers TMDB no longer reports (availability refresh, not append-only).
    for sig, row in existing.items():
        if sig not in seen:
            db.delete(row)


async def run_sync(db: Session, api_key: str, country: str,
                   extra_countries: list[str] | None = None,
                   pages: int = DEFAULT_SYNC_PAGES) -> dict:
    """Full catalog sync. One watch-providers call returns EVERY region, so
    tracking extra regions costs zero additional TMDB requests."""
    client = TMDBClient(api_key)
    countries = [country] + [c for c in (extra_countries or []) if c != country]
    sync_state.update(status="running", detail="fetching catalog", error_kind=None)
    try:
        genre_maps = {
            "movie": await client.genres("movie"),
            "tv": await client.genres("tv"),
        }
        pages = max(1, min(pages, MAX_SYNC_PAGES))
        items: list[MediaItem] = []
        seen: set[tuple[str, int | None]] = set()
        # Popular skews to new releases (paid subscriptions); top-rated brings the
        # back-catalog that free/ad-supported services actually carry.
        for media_type in ("movie", "tv"):
            for kind in ("popular", "top_rated"):
                for page in range(1, pages + 1):
                    for r in await client.titles_list(media_type, kind, page=page, region=country):
                        if (media_type, r["id"]) in seen:
                            continue
                        seen.add((media_type, r["id"]))
                        items.append(_upsert_media_item(db, media_type, r, genre_maps[media_type]))
        # Availability refresh covers the WHOLE catalog, including titles that
        # were imported via search and are no longer in the popular pages.
        for it in db.scalars(select(MediaItem).where(MediaItem.media_type.in_(["movie", "tv"]))):
            if (it.media_type, it.tmdb_id) not in seen:
                seen.add((it.media_type, it.tmdb_id))
                items.append(it)
        db.commit()

        sync_state["detail"] = (
            f"refreshing availability for {len(items)} titles · {', '.join(countries)}")
        by_tmdb_id, by_key = _service_lookup(db)
        sem = asyncio.Semaphore(_PROVIDER_CONCURRENCY)

        async def fetch(it: MediaItem) -> tuple[MediaItem, dict]:
            async with sem:
                if it.tmdb_id is None:
                    return it, {}
                try:
                    return it, await client.watch_providers(it.media_type, it.tmdb_id)
                except Exception as exc:  # keep the sync going; log without secrets
                    logger.warning("watch_providers failed for %s/%s: %s",
                                   it.media_type, it.tmdb_id, exc)
                    return it, {}

        results = await asyncio.gather(*(fetch(it) for it in items))
        # Write in chunks: commit every N titles (releasing the write-lock so
        # interactive requests get a turn) and yield the event loop between
        # chunks, instead of one long lock-held transaction that stalls reads.
        for i, (item, regions) in enumerate(results):
            for c in countries:
                country_data = regions.get(c)
                if country_data:
                    _upsert_availability(db, item, c, country_data, by_tmdb_id, by_key)
            if (i + 1) % 100 == 0:
                db.commit()
                await asyncio.sleep(0)
        # Prune regions no longer tracked.
        db.execute(sa_delete(Availability).where(Availability.country.notin_(countries)))
        db.commit()

        # Predict a likely streaming home for UPCOMING titles that came back with
        # no availability, so their "not streaming yet" cards can hint where they
        # will land. Bounded — upcoming, unstreamed titles are a small minority.
        cur_year = datetime.now(UTC).year

        def _no_stream(it: MediaItem) -> bool:
            return not any(a.country == country and a.offer_type in ("flatrate", "free", "ads")
                           for a in it.availabilities)

        upcoming = [it for it in items
                    if it.tmdb_id is not None and not it.extra.get("expected_checked")
                    and (it.year or 9999) >= cur_year and _no_stream(it)][:400]

        async def infer_one(it: MediaItem) -> None:
            if it.tmdb_id is None:
                return
            async with sem:
                try:
                    detail = await client.detail(it.media_type, it.tmdb_id)
                except Exception as exc:
                    logger.debug("detail fetch failed for %s: %s", it.id, exc)
                    return
                it.extra = {**it.extra, "expected_checked": True,
                            "expected_service": _expected_from_detail(detail, it.media_type, by_key)}

        if upcoming:
            sync_state["detail"] = f"inferring likely home for {len(upcoming)} upcoming titles"
            await asyncio.gather(*(infer_one(it) for it in upcoming))
            db.commit()

        # Trending: TMDB's own weekly list, so "what's everyone watching" needs
        # no scraping and works on a stock install. Stored as ids and resolved
        # against the catalog at render time, because the shelf builder is sync.
        try:
            sync_state["detail"] = "fetching what's trending"
            trending = await client.trending("week")
            settings_store.set_setting(db, "trending_ids", json.dumps(
                [[r["media_type"], r["id"]] for r in trending if r.get("id")]))
        except Exception as exc:
            logger.debug("trending fetch failed: %s", exc)  # a missing rail, not a failed sync

        # Netflix Top 10: Netflix publishes this weekly as open data, so
        # "Popular right now" works on a stock install with no tooling. The
        # fetch is a conditional GET (a 304 most nights costs nothing) and an
        # empty or failed week never clears the rail — import only real rows.
        try:
            sync_state["detail"] = "fetching the Netflix Top 10"
            from app.providers import netflix_top10
            from app.services import list_import
            top = await netflix_top10.latest_top10(db, countries)
            if top:
                await list_import.import_list(
                    db, api_key, source=netflix_top10.SOURCE_KEY,
                    items=[list_import.ImportItem(**t) for t in top],
                    countries=countries, list_type="top10", replace=True)
        except Exception as exc:
            logger.debug("netflix top10 fetch failed: %s", exc)

        now = datetime.now(UTC).isoformat()
        settings_store.set_setting(db, "catalog_synced_at", now)
        sync_state.update(status="idle", detail=None, last_completed=now, error_kind=None)
        return {"titles": len(items)}
    except Exception as exc:
        db.rollback()
        kind = "auth" if isinstance(exc, TMDBError) and "rejected the key" in str(exc) else "network"
        sync_state.update(status="error", detail=str(exc), error_kind=kind)
        raise


async def import_title(db: Session, api_key: str, media_type: str, tmdb_id: int,
                       countries: str | list[str]) -> MediaItem:
    """Import a single title found via search (M2): detail + availability for
    every tracked region, on demand."""
    if isinstance(countries, str):
        countries = [countries]
    client = TMDBClient(api_key)
    detail = await client.detail(media_type, tmdb_id)
    genre_names = [g["name"] for g in detail.get("genres", [])]
    r = {
        "id": tmdb_id,
        "title": detail.get("title") or detail.get("name"),
        "release_date": detail.get("release_date") or detail.get("first_air_date") or "",
        "overview": detail.get("overview"),
        "poster_path": detail.get("poster_path"),
        "backdrop_path": detail.get("backdrop_path"),
        "genre_ids": [],
        "popularity": detail.get("popularity", 0.0),
        "vote_average": detail.get("vote_average"),
    }
    item = _upsert_media_item(db, media_type, r, {})
    item.genres = genre_names
    runtime = detail.get("runtime") or (detail.get("episode_run_time") or [None])[0]
    item.runtime_minutes = runtime
    regions = await client.watch_providers(media_type, tmdb_id)
    by_tmdb_id, by_key = _service_lookup(db)
    for c in countries:
        country_data = regions.get(c)
        if country_data:
            _upsert_availability(db, item, c, country_data, by_tmdb_id, by_key)
    db.commit()
    return item


# ---------- Read side (shelf / title page) ----------

def search_query(title: str) -> str:
    """Simplify a title for service search boxes: strict search engines choke on
    subtitles and parentheticals ("All Elite Wrestling: Dynamite" → Tubi lists
    "AEW: Dynamite"). The stem matches far more often than the full string."""
    q = re.sub(r"\s*\([^)]*\)", "", title).strip()
    if ":" in q:
        stem = q.split(":", 1)[0].strip()
        if len(stem) >= 3:
            q = stem
    return q or title


def _deep_link(service: Service, title: str, tmdb_link: str | None) -> str | None:
    """Fallback chain per plan failure modes: template → TMDB watch page → homepage."""
    if service.deep_link_template:
        return service.deep_link_template.replace("{query}", urllib.parse.quote(search_query(title)))
    return tmdb_link or service.homepage_url


def _badge(avail: Availability, item: MediaItem, subscribed_ids: set[int]) -> dict:
    svc = avail.service
    return {
        "service_key": svc.key,
        "service_name": svc.name,
        "logo": svc.logo_url,
        "offer_type": avail.offer_type,
        "owned": svc.id in subscribed_ids and avail.offer_type in ("flatrate", "free", "ads"),
        "deep_link": _deep_link(svc, item.title, avail.tmdb_link),
        "price": avail.price,
        "signup_url": svc.signup_url,
        "sso_note": svc.sso_note,
        "plan_price": pricing.price_for(svc.key),  # concierge: known base-plan price
        "country": avail.country,
        # Availability rows show last-checked age on hover (plan failure modes).
        "checked_at": avail.updated_at.isoformat() if avail.updated_at else None,
    }


def serialize_item(item: MediaItem, subscribed_ids: set[int], country: str) -> dict:
    badges = [_badge(a, item, subscribed_ids)
              for a in item.availabilities if a.country == country]
    # Owned first, then streaming before rent/buy.
    order = {"flatrate": 0, "free": 1, "ads": 2, "rent": 3, "buy": 4}
    badges.sort(key=lambda b: (not b["owned"], order.get(b["offer_type"], 9)))
    owned = any(b["owned"] for b in badges)
    unlock = next((b for b in badges if not b["owned"] and b["offer_type"] == "flatrate"), None)
    return {
        "id": item.id,
        "media_type": item.media_type,
        "tmdb_id": item.tmdb_id,
        "title": item.title,
        "year": item.year,
        "poster": poster_url(item.poster_path),
        "backdrop": poster_url(item.backdrop_path, "w780"),
        "rating": item.rating,
        "ratings": item.extra.get("ratings") or {},
        "genres": item.genres,
        "owned": owned,
        "unlock_service": unlock["service_name"] if unlock else None,
        "badges": badges,
        # Studio-inferred "expected on X" hint — only when nothing streams (the
        # "not streaming yet" card); a prediction, so the UI dims/labels it.
        "expected_service": item.extra.get("expected_service") if not badges else None,
    }


def serialize_item_multi(item: MediaItem, subs: set[int], countries: list[str]) -> dict:
    """"All regions" serialization: home badges plain, other regions tagged
    with their code; owned means owned anywhere you track."""
    base = serialize_item(item, subs, countries[0])
    for c in countries[1:]:
        for b in serialize_item(item, subs, c)["badges"]:
            b["service_name"] = f"{b['service_name']} · {c}"
            base["badges"].append(b)
    base["owned"] = any(b["owned"] for b in base["badges"])
    unlock = next((b for b in base["badges"]
                   if not b["owned"] and b["offer_type"] == "flatrate"), None)
    base["unlock_service"] = unlock["service_name"] if unlock else None
    return base


def _serialize_pool(items: Sequence[MediaItem], subs: set[int], country: str,
                    all_countries: list[str] | None) -> list[dict]:
    if all_countries and len(all_countries) > 1:
        return [serialize_item_multi(i, subs, all_countries) for i in items]
    return [serialize_item(i, subs, country) for i in items]


def subscribed_service_ids(db: Session) -> set[int]:
    return set(db.scalars(select(UserSub.service_id).where(UserSub.subscribed.is_(True))))


_CHANNEL_SUFFIXES = (" amazon channel", " roku premium channel", " apple tv channel")


def _channel_parent_key(label: str) -> str | None:
    low = label.lower()
    for suffix in _CHANNEL_SUFFIXES:
        if low.endswith(suffix):
            base = low[: -len(suffix)].strip()
            return _TMDB_NAME_OVERRIDES.get(base, _slugify(base))
    return None


def _service_rails(serialized: list[dict]) -> list[dict]:
    """By-service shelf view: one rail per service — what's on Netflix, Prime, …
    Subscribed services first, then the rest by catalog size."""
    by_service: dict[str, dict] = {}
    for s in serialized:
        for b in s["badges"]:
            if b["offer_type"] not in ("flatrate", "free", "ads"):
                continue
            rail = by_service.setdefault(b["service_key"], {
                "key": f"svc_{b['service_key']}",
                "label": b["service_name"],
                "owned": b["owned"],
                "items": [],
                "_seen": set(),
            })
            if s["id"] not in rail["_seen"]:
                rail["_seen"].add(s["id"])
                rail["items"].append(s)

    # Fold "<X> Amazon/Roku/Apple TV Channel" rails into their parent service's
    # rail — same content, one shelf row. The checklist keeps them separate
    # (a channel is its own purchase); this is display reconciliation only.
    for svc_key in list(by_service):
        rail = by_service[svc_key]
        parent_key = _channel_parent_key(rail["label"])
        if not parent_key or parent_key == svc_key:
            continue
        parent = by_service.get(parent_key)
        if parent is None:
            continue
        for item in rail["items"]:
            if item["id"] not in parent["_seen"]:
                parent["_seen"].add(item["id"])
                parent["items"].append(item)
        parent["owned"] = parent["owned"] or rail["owned"]
        del by_service[svc_key]
    rails = sorted(by_service.values(), key=lambda r: (not r["owned"], -len(r["items"])))
    for r in rails:
        del r["_seen"]
        r["total"] = len(r["items"])
    shown, overflow = rails[:15], rails[15:]
    # Nothing silently vanishes from this view: titles only on smaller services
    # land in "Other services"; titles nowhere land in the explicit tail rail.
    shown_ids = {i["id"] for r in shown for i in r["items"]}
    other = [i for r in overflow for i in r["items"] if i["id"] not in shown_ids]
    other = list({i["id"]: i for i in other}.values())
    if other:
        shown.append({"key": "svc_other", "label": "Other services", "owned": False,
                      "items": other, "total": len(other)})
    not_streaming = [s for s in serialized
                     if not any(b["offer_type"] in ("flatrate", "free", "ads")
                                for b in s["badges"])]
    if not_streaming:
        shown.append({"key": "svc_none", "label": "Not streaming anywhere", "owned": False,
                      "items": not_streaming, "total": len(not_streaming)})
    return shown


def _iso(when: datetime | None) -> str | None:
    return when.isoformat() if when else None


def _imported_list_rails(db: Session, by_id: dict[int, dict]) -> list[dict]:
    """Rails built from imported lists: unified Watchlist, then "Popular right
    now" from per-service Top 10s (rank-ordered). `by_id` is the already
    filtered/serialized pool so these respect region, media-type and filter.

    A show you have started drops out of Watchlist: "want to watch" and "part
    way through" are states of one list, not two lists, and showing the same
    poster in both rails on one screen is just confusing. Top 10 keeps it —
    that is a fact about the service, not about your intent.
    """
    from app.models import LibraryEntry, Service
    from app.services import progress

    started = set(progress.tracked_shows(db))

    # outerjoin, not join: entries you added yourself have no service — they
    # came from you, not from a list on Netflix.
    rows = db.execute(
        select(LibraryEntry, Service.name, Service.logo_url)
        .outerjoin(Service, Service.id == LibraryEntry.service_id)
        .where(LibraryEntry.entry_type.in_(
                   ["watchlist", WATCHLIST_MANUAL, "top10"]),
               LibraryEntry.media_item_id.isnot(None))
    ).all()

    # Watchlist is unified across services, so each card carries its source
    # list ("on your Tubi list") — the availability badge shows where it streams,
    # which can differ from the list you added it to.
    watchlist_map: dict[int, dict] = {}
    # Top 10s across all services fold into ONE "Popular right now" rail: a title
    # trending on more services ranks higher, ties broken by best rank.
    popular: dict[int, dict] = {}     # item_id -> {item, services:set, best:int}
    # Newest row per rail. A scheduled clip that quietly stops working leaves
    # the rail looking healthy while it serves last month's data, so the age
    # is the only thing that gives it away.
    freshest: dict[str, datetime] = {}

    def note_age(rail_key: str, when: datetime | None) -> None:
        if when is None:
            return
        seen = freshest.get(rail_key)
        if seen is None or when > seen:
            freshest[rail_key] = when

    for entry, svc_name, svc_logo in rows:
        item = by_id.get(entry.media_item_id)
        if item is None:
            continue
        if entry.entry_type in ("watchlist", WATCHLIST_MANUAL):
            note_age("watchlist", entry.created_at)
            if entry.media_item_id in started:
                continue  # now in Continue watching — one list, one place
            wl = watchlist_map.get(item["id"])
            if wl is None:
                watchlist_map[item["id"]] = {**item, "list_source": svc_name,
                                             "list_source_logo": svc_logo}
            elif svc_name and not wl["list_source"]:
                # Added by hand first, then found on a service list — name it.
                wl["list_source"], wl["list_source_logo"] = svc_name, svc_logo
            elif svc_name and svc_name not in wl["list_source"]:
                wl["list_source"] += f", {svc_name}"
                wl["list_source_logo"] = None  # multiple sources → name, not one logo
        elif entry.entry_type == "top10":
            rank = (entry.payload or {}).get("rank") or 99
            agg = popular.setdefault(item["id"], {"item": item, "services": set(), "best": 99})
            agg["services"].add(svc_name)
            agg["best"] = min(agg["best"], rank)
            note_age("popular", entry.created_at)

    rails: list[dict] = []
    if watchlist_map:
        # "Want to watch" rather than "Watchlist": next to "Continue watching"
        # the old name read as "things I'm watching", which is the opposite.
        rails.append({"key": "watchlist", "label": "Want to watch",
                      "items": list(watchlist_map.values()),
                      "updated_at": _iso(freshest.get("watchlist"))})
    if popular:
        ranked = sorted(popular.values(), key=lambda a: (-len(a["services"]), a["best"]))
        # No per-rail cap here — the shelf's general 40-item rail cap applies, with
        # a "see all N" into the full browse grid for the remainder.
        rails.append({"key": "popular", "label": "Popular right now",
                      "items": [a["item"] for a in ranked],
                      "updated_at": _iso(freshest.get("popular"))})
    return rails


def _trending_rail(db: Session, by_id: dict[int, dict]) -> list[dict]:
    """"Trending this week" — TMDB's own weekly list, refreshed by the sync.

    This is the rail every install gets, no key beyond TMDB and no scraping.
    "Popular right now" below it is built from per-service Top 10 lists — the
    sync fills Netflix's from their published data, and imports can add more.

    Ids are matched against the catalog rather than imported: a trending title
    the catalog hasn't synced simply doesn't appear, which is better than a rail
    of cards with no availability behind them.
    """
    raw = settings_store.get_setting(db, "trending_ids")
    if not raw:
        return []
    try:
        ranked = json.loads(raw)
    except ValueError:
        return []
    by_tmdb = {(s["media_type"], s["tmdb_id"]): s for s in by_id.values() if s.get("tmdb_id")}
    items = [by_tmdb[(mt, tid)] for mt, tid in ranked if (mt, tid) in by_tmdb]
    if not items:
        return []
    return [{"key": "trending", "label": "Trending this week", "items": items}]


def _continue_watching_rail(db: Session, by_id: dict[int, dict]) -> list[dict]:
    """"Continue watching" — shows started and not finished, most recent first.

    This is the half of issue #2 that tick-boxes alone don't deliver: JustWatch
    sorts tracked shows into Continue Watching / Caught Up / Seen, and it's the
    shelf rail, not the title page, that answers "what do I put on tonight".

    Only shows with cached season data can be placed, which is exactly the set
    that has ever been marked — you cannot mark an episode without opening the
    show, and opening it caches the seasons.
    """
    from app.services import progress

    tracked = progress.tracked_shows(db)
    if not tracked:
        return []
    recency = progress.last_marked_at(db)
    entries = []
    for item_id, seen in tracked.items():
        card = by_id.get(item_id)
        if card is None:
            continue  # filtered out by region/ownership/media-type — respect that
        item = db.get(MediaItem, item_id)
        if item is None or item.media_type != "tv":
            continue
        state = progress.state_of(item, seen)
        if state["state"] != progress.WATCHING:
            continue
        entries.append((recency.get(item_id), {
            **card,
            "next_up": state["next_up"],
            "unwatched_aired": state["unwatched_aired"],
            "watched_episodes": state["watched_episodes"],
            "total_episodes": state["total_episodes"],
        }))
    if not entries:
        return []
    entries.sort(key=lambda pair: (pair[0] is None, pair[0]), reverse=True)
    return [{"key": "continue_watching", "label": "Continue watching",
             "items": [card for _, card in entries]}]


def _apply_filter(serialized: list[dict], flt: str) -> list[dict]:
    """Ownership filter, applied BEFORE rails are capped — so 'On my services'
    means every owned title, not owned ∩ top-40-by-popularity."""
    if flt == "mine":
        return [s for s in serialized if s["owned"]]
    if flt == "elsewhere":
        return [s for s in serialized if not s["owned"]]
    if flt.startswith("svc:"):
        key = flt.removeprefix("svc:")
        return [s for s in serialized
                if any(b["owned"] and b["service_key"] == key for b in s["badges"])]
    return serialized


def _category_rails(pool: list[dict]) -> list[dict]:
    rails = [
        {"key": "movies", "label": "Movies",
         "items": [s for s in pool if s["media_type"] == "movie"]},
        {"key": "shows", "label": "Shows",
         "items": [s for s in pool if s["media_type"] == "tv"]},
    ]
    # Per-genre rails for the most common genres.
    genre_counts: dict[str, int] = {}
    for s in pool:
        for g in s["genres"]:
            genre_counts[g] = genre_counts.get(g, 0) + 1
    top_genres = sorted(genre_counts, key=lambda g: genre_counts[g], reverse=True)[:4]
    for g in top_genres:
        rails.append({"key": f"genre_{_slugify(g)}", "label": g,
                      "items": [s for s in pool if g in s["genres"]]})
    return rails


def _sort_clause(sort: str) -> list:
    """order_by terms for the user-chosen sort. Default popularity-desc; A→Z is
    case-insensitive; newest-first leaves NULL years last (SQLite sorts them last
    under DESC) and breaks ties by popularity."""
    if sort == "title":
        return [func.lower(MediaItem.title).asc()]
    if sort == "year":
        return [MediaItem.year.desc(), MediaItem.popularity.desc()]
    return [MediaItem.popularity.desc()]


SCORE_SORTS = ("tmdb", "imdb", "rt", "metacritic", "combined")

# External sources; a title needs one of them to get a combined score, since a
# TMDB average alone says nothing about how many people voted.
_EXTERNAL = ("imdb", "rt", "metacritic")
_FULL_TRUST_VOTES = 5000  # below this many IMDb votes the score leans to 50


def _trust(item: dict) -> float:
    votes = str((item.get("ratings") or {}).get("imdb_votes") or "").replace(",", "")
    if not votes.isdigit():
        return 0.5
    return min(1.0, int(votes) / _FULL_TRUST_VOTES)


def _add_combined(items: list[dict]) -> None:
    """Set item["combined"] = {score 0-100, sources}. Each source is turned into
    a percentile first, because a 90 on Rotten Tomatoes and a 9.0 on IMDb are
    nowhere near equally rare. All sources rank against the same titles: the
    ones carrying at least one external rating."""
    rated = [i for i in items if any(_score(i, s) > 0 for s in _EXTERNAL)]
    sources = (*_EXTERNAL, "tmdb")
    population = {s: sorted(v for i in rated if (v := _score(i, s)) > 0)
                  for s in sources}
    for item in rated:
        ranks = []
        for s in sources:
            value = _score(item, s)
            if value > 0:
                values = population[s]
                mid = bisect_left(values, value) + bisect_right(values, value)
                ranks.append(50 * mid / len(values))
        mean = sum(ranks) / len(ranks)
        item["combined"] = {"score": round(50 + (mean - 50) * _trust(item), 1),
                            "sources": len(ranks)}


def _score(item: dict, sort: str) -> float:
    """The score a card is sorted by; -1 when unknown, so it lands last."""
    if sort == "tmdb":
        raw = item.get("rating")
    elif sort == "combined":
        raw = (item.get("combined") or {}).get("score")
    else:
        raw = (item.get("ratings") or {}).get(sort)
    try:
        value = float(str(raw).rstrip("%"))
    except ValueError:
        return -1.0
    return value if value > 0 else -1.0


def _sort_by_score(items: list[dict], sort: str) -> list[dict]:
    """Highest first; stable, so ties and unscored titles stay popularity-ordered."""
    if sort not in SCORE_SORTS:
        return items
    if sort == "combined":
        _add_combined(items)
    return sorted(items, key=lambda i: -_score(i, sort))


def _sort_watchlist(rails: list[dict], ordered: list[dict]) -> None:
    """Make "Want to watch" follow the chosen sort, like every other rail."""
    position = {s["id"]: n for n, s in enumerate(ordered)}
    for rail in rails:
        if rail["key"] == "watchlist":
            rail["items"].sort(key=lambda i: position.get(i["id"], len(position)))


def build_shelf(db: Session, country: str, view: str = "categories",
                flt: str = "all", media_type: str | None = None,
                all_countries: list[str] | None = None,
                sort: str = "popularity", genre: str | None = None) -> dict:
    items = db.scalars(
        select(MediaItem)
        .where(MediaItem.media_type.in_(["movie", "tv"]))
        .options(selectinload(MediaItem.availabilities).selectinload(Availability.service))
        .order_by(*_sort_clause(sort))
    ).all()
    subs = subscribed_service_ids(db)
    serialized = _sort_by_score(_serialize_pool(items, subs, country, all_countries), sort)
    # Media-type tabs (Movies/Shows) scope everything below; "All" leaves it unified.
    if media_type in ("movie", "tv"):
        serialized = [s for s in serialized if s["media_type"] == media_type]
    # Every genre present (for the picker), taken BEFORE the genre filter narrows.
    all_genres = sorted({g for s in serialized for g in s["genres"]})
    # Genre filter scopes every rail to titles carrying that genre.
    if genre:
        serialized = [s for s in serialized if genre in s["genres"]]

    # Imported-list rails (Watchlist, Top 10) are personal, not catalog rails:
    # they lead BOTH views. Under "All"/"On my services" they respect the
    # ownership filter (so "On my services" shows only what you can actually
    # watch — all gold, no gray). Exception: "Popular right now" is a discovery
    # rail, so under "Not on my services" it shows the FULL aggregated trending
    # list (Watchlist stays hidden there — it's personal).
    if flt in ("all", "mine"):
        by_id = {s["id"]: s for s in _apply_filter(serialized, flt)}
        # Continue watching leads the personal rails: a half-finished show is a
        # more specific answer to "what now" than a saved title.
        list_rails = (_continue_watching_rail(db, by_id)
                      + _imported_list_rails(db, by_id)
                      + _trending_rail(db, by_id))
    elif flt == "elsewhere":
        # Discovery rails only under "not on my services" — the personal ones
        # (watchlist, continue watching) would be a contradiction there.
        all_by_id = {s["id"]: s for s in serialized}
        list_rails = ([r for r in _imported_list_rails(db, all_by_id) if r["key"] == "popular"]
                      + _trending_rail(db, all_by_id))
    else:
        list_rails = []
    if media_type in ("movie", "tv") or sort != "popularity":
        _sort_watchlist(list_rails, serialized)

    if view == "services":
        # Rails are built from everything; the filter then selects RAILS —
        # your services vs the rest — never items inside another service's rail.
        rails = _service_rails(serialized)
        if flt == "mine":
            rails = [r for r in rails if r.get("owned")]
        elif flt == "elsewhere":
            rails = [r for r in rails if not r.get("owned")]
        elif flt.startswith("svc:"):
            rails = [r for r in rails if r["key"] == f"svc_{flt.removeprefix('svc:')}"]
    else:
        pool = _apply_filter(serialized, flt)
        rails = _category_rails(pool)
    if view == "services":
        # This view's rails are services. Discovery belongs to the categories
        # view, where a rail is a way of looking rather than a place to watch.
        list_rails = [r for r in list_rails if r["key"] != "trending"]
    rails = list_rails + rails

    service_count = len({b["service_key"] for s in serialized for b in s["badges"]})
    # Rails cap their length for the horizontal scroll; total counts let the UI
    # offer "see all N" into the full-grid browse page — filter-aware, so the
    # number always matches what clicking it opens.
    for r in rails:
        r["total"] = len(r["items"])
        r["items"] = r["items"][:40]
        r.pop("_seen", None)
    # Chips offer only subscribed services that actually appear on this shelf —
    # music services (Spotify, YouTube Music) hold no movie/TV availability and
    # would always filter to nothing.
    chip_services: dict[str, str] = {}
    for s in serialized:
        for b in s["badges"]:
            if b["owned"]:
                existing = chip_services.get(b["service_key"])
                # Prefer the untagged (home-region) name over "Name · CC".
                if existing is None or ("·" in existing and "·" not in b["service_name"]):
                    chip_services[b["service_key"]] = b["service_name"]
    subscribed_services = sorted(
        ({"key": k, "name": v} for k, v in chip_services.items()),
        key=lambda x: x["name"])
    return {
        "stats": {"titles": len(serialized), "services": service_count,
                  "subscribed": len(subs)},
        "rails": [r for r in rails if r["items"]],
        "subscribed_services": subscribed_services,
        "all_genres": all_genres,
        "filter": flt,
        "sync": dict(sync_state),
        "country": country,
        # Stale-catalog banner data: the shelf never blanks, it just shows its age.
        "synced_at": settings_store.get_setting(db, "catalog_synced_at"),
    }


def build_rail(db: Session, country: str, rail_key: str, flt: str = "all",
               media_type: str | None = None,
               all_countries: list[str] | None = None,
               sort: str = "popularity", genre: str | None = None) -> dict | None:
    """Full, uncapped contents of one shelf rail — the "see all" browse page."""
    items = db.scalars(
        select(MediaItem)
        .where(MediaItem.media_type.in_(["movie", "tv"]))
        .options(selectinload(MediaItem.availabilities).selectinload(Availability.service))
        .order_by(*_sort_clause(sort))
    ).all()
    subs = subscribed_service_ids(db)
    serialized = _sort_by_score(_serialize_pool(items, subs, country, all_countries), sort)
    if media_type in ("movie", "tv"):
        serialized = [s for s in serialized if s["media_type"] == media_type]
    if genre:  # keep "see all" consistent with the shelf's genre filter
        serialized = [s for s in serialized if genre in s["genres"]]

    if rail_key.startswith("svc_"):
        # Reuse the exact rail construction (channel folds, other, none) so
        # "see all" always matches what the shelf showed. Service rails are
        # whole-service views; the ownership filter selects rails, not items.
        rails = _service_rails(serialized)
        rail = next((r for r in rails if r["key"] == rail_key), None)
        if rail is None:
            return None
        rail.pop("_seen", None)
        return {"key": rail_key, "label": rail["label"], "items": rail["items"]}

    pool = _apply_filter(serialized, flt)
    if rail_key == "trending":
        # Same discovery treatment as "popular": under "not on my services" it
        # shows the whole trending list, not just the slice you can't watch.
        lookup = serialized if flt == "elsewhere" else pool
        rails = _trending_rail(db, {s["id"]: s for s in lookup})
        return rails[0] if rails else None
    if rail_key in ("watchlist", "popular") or rail_key.startswith("leaving_"):
        # "Popular right now" is a discovery rail: under "Not on my services" it
        # uses the full trending list (matching the shelf), not the not-owned slice.
        lookup = serialized if (rail_key == "popular" and flt == "elsewhere") else pool
        rail = next((r for r in _imported_list_rails(db, {s["id"]: s for s in lookup})
                     if r["key"] == rail_key), None)
        if rail is not None:
            _sort_watchlist([rail], serialized)
        return rail  # None → 404 in the endpoint
    if rail_key == "movies":
        return {"key": rail_key, "label": "Movies",
                "items": [s for s in pool if s["media_type"] == "movie"]}
    if rail_key == "shows":
        return {"key": rail_key, "label": "Shows",
                "items": [s for s in pool if s["media_type"] == "tv"]}
    if rail_key.startswith("genre_"):
        slug = rail_key.removeprefix("genre_")
        label = next((g for s in serialized for g in s["genres"] if _slugify(g) == slug), None)
        if label is None:
            return None
        return {"key": rail_key, "label": label,
                "items": [s for s in pool if label in s["genres"]]}
    return None


async def world_availability(api_key: str | None, media_type: str, tmdb_id: int | None,
                             exclude: list[str]) -> list[dict]:
    """"In other regions": streaming regions beyond the tracked ones (geography
    axis — deliberately NOT named "elsewhere", which is the ownership axis in
    §4.2/§4.4). Display-only information (plan boundary: no circumvention
    guidance). Reuses the TMDB response already cached by the sync."""
    if not api_key or tmdb_id is None:
        return []
    try:
        regions = await TMDBClient(api_key).watch_providers(media_type, tmdb_id)
    except Exception:
        return []
    out = []
    for country in sorted(regions):
        if country in exclude or len(country) != 2:
            continue
        names: list[str] = []
        for field in ("flatrate", "free", "ads"):
            for p in regions[country].get(field, []) or []:
                if p.get("provider_name") and p["provider_name"] not in names:
                    names.append(p["provider_name"])
        if names:
            out.append({"country": country, "services": names[:4],
                        "more": max(0, len(names) - 4)})
    return out[:40]


async def ensure_trailer(db: Session, item_id: int, api_key: str | None) -> None:
    """Lazily fetch the trailer's YouTube key on first title-page visit (M3)."""
    item = db.get(MediaItem, item_id)
    if item is None or item.extra.get("videos_checked") or not api_key or item.tmdb_id is None:
        return
    try:
        videos = await TMDBClient(api_key).videos(item.media_type, item.tmdb_id)
    except Exception as exc:
        logger.debug("trailer fetch failed for %s: %s", item_id, exc)
        return
    trailer = next(
        (v for v in videos if v.get("site") == "YouTube" and v.get("type") == "Trailer"),
        next((v for v in videos if v.get("site") == "YouTube"), None),
    )
    item.extra = {**item.extra, "videos_checked": True,
                  "trailer_youtube_id": trailer.get("key") if trailer else None}
    db.commit()


RATINGS_MAX_AGE = timedelta(days=30)


async def ensure_ratings(db: Session, item_id: int, tmdb_key: str | None,
                         omdb_key: str | None, refresh: bool = False) -> bool:
    """Lazily enrich a title with IMDb/RT/Metacritic on first view, via OMDb
    (optional). No-op without an OMDb key — TMDB's own score always shows."""
    item = db.get(MediaItem, item_id)
    if item is None or not omdb_key or item.tmdb_id is None:
        return True
    if item.extra.get("ratings_checked") and not refresh:
        return True
    from app.providers.omdb import OMDbClient, OMDbError

    imdb_id = item.extra.get("imdb_id")
    if not imdb_id and tmdb_key:
        try:
            ext = await TMDBClient(tmdb_key).external_ids(item.media_type, item.tmdb_id)
            imdb_id = ext.get("imdb_id")
        except Exception as exc:
            logger.debug("external_ids failed for %s: %s", item_id, exc)
    ratings: dict = {}
    if imdb_id:
        try:
            ratings = await OMDbClient(omdb_key).ratings(imdb_id)
        except OMDbError as exc:
            logger.debug("OMDb ratings failed for %s: %s", imdb_id, exc)
            if "not found" not in str(exc).lower():
                return False  # transient — don't mark checked, retry next view
    item.extra = {**item.extra, "ratings_checked": True, "imdb_id": imdb_id, "ratings": ratings,
                  "ratings_checked_at": datetime.now(UTC).isoformat()}
    db.commit()
    return True


async def backfill_ratings(db: Session, tmdb_key: str | None, omdb_key: str | None,
                           limit: int = 400) -> int:
    """Fetch or refresh scores for everything on "Want to watch", so sorting by
    them works without opening each title first. Capped well under OMDb's free
    1,000 calls a day; stops early if OMDb keeps failing."""
    from app.models import LibraryEntry

    if not omdb_key:
        return 0
    items = db.scalars(
        select(MediaItem)
        .join(LibraryEntry, LibraryEntry.media_item_id == MediaItem.id)
        .where(LibraryEntry.entry_type.in_(["watchlist", WATCHLIST_MANUAL]))
        .distinct()
    ).all()
    cutoff = (datetime.now(UTC) - RATINGS_MAX_AGE).isoformat()
    due = [i.id for i in items if (i.extra.get("ratings_checked_at") or "") < cutoff]
    done = failures = 0
    for item_id in due[:limit]:
        if await ensure_ratings(db, item_id, tmdb_key, omdb_key, refresh=True):
            done, failures = done + 1, 0
        else:
            failures += 1
            if failures >= 5:
                break
    return done


def _expected_from_detail(detail: dict, media_type: str,
                          by_key: dict[str, Service]) -> dict | None:
    """Turn an inferred (key, name) into the card-ready dict, pulling the real
    service's display name + logo when we carry it. A prediction, not data."""
    from app.services.studio_home import infer_expected

    hit = infer_expected(detail, media_type)
    if hit is None:
        return None
    key, name = hit
    svc = by_key.get(key)
    return {"service_key": key,
            "service_name": svc.name if svc else name,
            "logo": svc.logo_url if svc else None}


async def ensure_expected_service(db: Session, item_id: int, api_key: str | None) -> None:
    """Lazily predict where an UPCOMING, not-yet-streaming title will likely land,
    from its studio/network (see ``studio_home``). Cached in ``extra`` like the
    other enrichers. A heuristic — never a confirmed availability badge."""
    item = db.get(MediaItem, item_id)
    if item is None or not api_key or item.tmdb_id is None:
        return
    if item.extra.get("expected_checked"):
        return
    # Only upcoming titles get a prediction — an old title with no availability
    # isn't "coming", it's just unlicensed. And skip anything already streaming.
    upcoming = item.year is None or item.year >= datetime.now(UTC).year
    streaming = any(a.offer_type in ("flatrate", "free", "ads") for a in item.availabilities)
    if not upcoming or streaming:
        item.extra = {**item.extra, "expected_checked": True, "expected_service": None}
        db.commit()
        return
    try:
        detail = await TMDBClient(api_key).detail(item.media_type, item.tmdb_id)
    except Exception as exc:
        logger.debug("detail fetch failed for %s: %s", item_id, exc)
        return  # transient — don't mark checked, retry next view
    _, by_key = _service_lookup(db)
    item.extra = {**item.extra, "expected_checked": True,
                  "expected_service": _expected_from_detail(detail, item.media_type, by_key)}
    db.commit()


async def ensure_details(db: Session, item_id: int, api_key: str | None) -> None:
    """Lazily fetch a title's keywords (tags) + top cast on first view, in one
    appended TMDB call. Cached in ``extra`` like the other enrichers."""
    item = db.get(MediaItem, item_id)
    if item is None or not api_key or item.tmdb_id is None:
        return
    # details_v 2 added each cast member's person `id` (clickable → person page);
    # older cached details (details_checked only) re-fetch once to gain it.
    if item.extra.get("details_v") == 2:
        return
    try:
        data = await TMDBClient(api_key).title_extras(item.media_type, item.tmdb_id)
    except Exception as exc:
        logger.debug("title_extras fetch failed for %s: %s", item_id, exc)
        return  # transient — don't mark checked, retry next view
    kw = data.get("keywords") or {}
    # Movies expose keywords under "keywords", TV under "results".
    raw_kw = kw.get("keywords") or kw.get("results") or []
    keywords = [k["name"] for k in raw_kw if k.get("name")][:15]
    cast = [{"id": c.get("id"), "name": c.get("name"), "character": c.get("character") or None,
             "profile": poster_url(c.get("profile_path"), "w185") if c.get("profile_path") else None}
            for c in (data.get("credits") or {}).get("cast", [])[:12] if c.get("name")]
    item.extra = {**item.extra, "details_checked": True, "details_v": 2,
                  "keywords": keywords, "cast": cast}
    db.commit()


async def ensure_seasons(db: Session, item_id: int, api_key: str | None) -> list[dict]:
    """Lazily cache a show's season list in ``extra`` (same pattern as keywords
    and cast). The list is small and near-static; episode lists are fetched per
    season on demand instead, so opening one show never pulls ten seasons.

    Season 0 is dropped — TMDB files specials there, and they are not part of a
    linear watch, so counting them would make every show unfinishable.
    """
    item = db.get(MediaItem, item_id)
    if item is None or item.media_type != "tv":
        return []
    # v2 added the airing metadata below; v1 caches re-fetch once to gain it.
    if item.extra.get("seasons_v") == 2:
        return item.extra.get("seasons") or []
    if not api_key or item.tmdb_id is None:
        return []
    try:
        detail = await TMDBClient(api_key).detail("tv", item.tmdb_id)
    except Exception as exc:
        logger.debug("season list fetch failed for %s: %s", item_id, exc)
        return []  # transient — don't cache, retry next view
    seasons = [{"season_number": s["season_number"], "name": s.get("name"),
                "episode_count": s.get("episode_count") or 0,
                "air_date": s.get("air_date") or None}
               for s in detail.get("seasons") or []
               if s.get("season_number")]
    # `last_episode_to_air` is what separates "caught up" from "behind": it says
    # how much of the show actually exists yet. It rides along on this same
    # detail call, so show state costs no extra requests.
    last = detail.get("last_episode_to_air") or None
    nxt = detail.get("next_episode_to_air") or None
    item.extra = {
        **item.extra, "seasons": seasons, "seasons_v": 2,
        "show_status": detail.get("status") or None,
        "last_aired": ({"season": last["season_number"], "episode": last["episode_number"]}
                       if last and last.get("season_number") else None),
        "next_air_date": (nxt or {}).get("air_date") or None,
    }
    db.commit()
    return seasons


async def season_episodes(api_key: str | None, tmdb_id: int, season_number: int) -> list[dict]:
    """Episode list for one season, straight from TMDB (its own 6-hour cache
    absorbs repeat views). Not persisted: it is display data, and caching it in
    SQLite would just be a staler copy of what the client already holds."""
    if not api_key:
        return []
    try:
        data = await TMDBClient(api_key).season(tmdb_id, season_number)
    except Exception as exc:
        logger.debug("season %s fetch failed for tv/%s: %s", season_number, tmdb_id, exc)
        return []
    return [{"episode_number": e["episode_number"], "name": e.get("name"),
             "air_date": e.get("air_date") or None,
             "runtime_minutes": e.get("runtime") or None,
             "overview": e.get("overview") or None,
             "still": poster_url(e.get("still_path"), "w185") if e.get("still_path") else None}
            for e in data.get("episodes") or [] if e.get("episode_number") is not None]


async def season_availability(db: Session, item_id: int, api_key: str | None,
                              country: str) -> list[dict]:
    """Where each season streams, for shows whose seasons are split across
    services — "seasons 1–4 on Prime, season 5 on Netflix", which the
    title-level endpoint cannot express because it answers for the whole show.

    A season counts as available as soon as a provider carries it; whether all
    its episodes have aired is a separate question and deliberately not asked
    (issue #2 — a mid-release season is still watchable).

    Not persisted: this is display data, the TMDB client already caches GETs for
    six hours, and storing it per country would duplicate the availability table
    in a JSON blob for no gain.
    """
    item = db.get(MediaItem, item_id)
    if item is None or item.media_type != "tv" or not api_key or item.tmdb_id is None:
        return []
    seasons = await ensure_seasons(db, item_id, api_key)
    if not seasons:
        return []
    client = TMDBClient(api_key)
    sem = asyncio.Semaphore(_PROVIDER_CONCURRENCY)
    tmdb_id = item.tmdb_id  # narrowed above; bind so the closure keeps the type

    async def fetch(season: dict) -> tuple[int, dict]:
        async with sem:
            try:
                regions = await client.season_watch_providers(
                    tmdb_id, season["season_number"])
            except Exception as exc:  # one bad season must not blank the rest
                logger.debug("season providers failed for %s s%s: %s",
                             item_id, season["season_number"], exc)
                return season["season_number"], {}
            return season["season_number"], regions.get(country) or {}

    results = await asyncio.gather(*(fetch(s) for s in seasons))

    by_tmdb_id = {s.tmdb_provider_id: s for s in db.scalars(select(Service))
                  if s.tmdb_provider_id}
    by_key = {s.key: s for s in db.scalars(select(Service))}
    subscribed = subscribed_service_ids(db)
    out = []
    for season_number, offers in results:
        rows = []
        seen_keys = set()
        # Streaming only — deliberately not rent/buy. Purchase options routinely
        # differ season to season while every season streams in the same place
        # (Black Mirror: all seven on Netflix, some also buyable), and treating
        # that as a "split" would show this block on shows that aren't split at
        # all. The title-level block already lists rent and buy for the show.
        for offer_type in ("flatrate", "free", "ads"):
            for provider in offers.get(offer_type) or []:
                svc = _resolve_service(db, provider, by_tmdb_id, by_key)
                if svc.key in seen_keys:
                    continue  # same service listed under two offer types
                seen_keys.add(svc.key)
                rows.append({"service_key": svc.key, "service_name": svc.name,
                             "logo": svc.logo_url, "offer_type": offer_type,
                             "owned": svc.id in subscribed
                                      and offer_type in ("flatrate", "free", "ads")})
        out.append({"season_number": season_number, "offers": rows})
    db.commit()  # _resolve_service may have auto-added services
    return out


def group_seasons_by_offers(seasons: list[dict]) -> list[dict]:
    """Fold runs of consecutive seasons that stream in the same places.

    "Seasons 1–4 · Prime Video" beats four identical rows, and the split is the
    only reason this block exists.
    """
    groups: list[dict] = []
    for season in seasons:
        signature = sorted(o["service_key"] for o in season["offers"])
        if groups and groups[-1]["_sig"] == signature \
                and groups[-1]["to"] == season["season_number"] - 1:
            groups[-1]["to"] = season["season_number"]
            continue
        groups.append({"_sig": signature, "from": season["season_number"],
                       "to": season["season_number"], "offers": season["offers"]})
    for g in groups:
        g.pop("_sig")
    return groups


async def ensure_runtime(db: Session, item: MediaItem, api_key: str | None) -> None:
    """Lazily fetch a title's runtime (bulk sync never does — TMDB list endpoints
    don't carry it). Cached on the row forever after; used by the lucky dice's
    time-limit filter."""
    if item.runtime_minutes is not None or not api_key or item.tmdb_id is None:
        return
    try:
        detail = await TMDBClient(api_key).detail(item.media_type, item.tmdb_id)
    except Exception as exc:
        logger.debug("runtime fetch failed for %s: %s", item.id, exc)
        return
    item.runtime_minutes = detail.get("runtime") or (detail.get("episode_run_time") or [None])[0]
    db.commit()


# ---------- Discovery: "More like this" + people (browse-by-actor/director) ----------

def resolve_discovery_cards(db: Session, raw: list[dict], country: str) -> list[dict]:
    """Turn raw TMDB items (recommendations / a person's credits) into cards.
    Titles already in the catalog get full availability + ownership and link
    straight to their page; the rest carry an import-on-click action (mirrors
    how search resolves TMDB hits). Deduped by (media_type, tmdb_id)."""
    subs = subscribed_service_ids(db)
    wanted = {(r.get("media_type"), r.get("id"))
              for r in raw if r.get("media_type") in ("movie", "tv") and r.get("id")}
    locals_: dict[tuple, MediaItem] = {}
    if wanted:
        rows = db.scalars(
            select(MediaItem)
            .where(MediaItem.media_type.in_(["movie", "tv"]),
                   MediaItem.tmdb_id.in_({tid for _, tid in wanted}))
            .options(selectinload(MediaItem.availabilities).selectinload(Availability.service))
        ).all()
        locals_ = {(m.media_type, m.tmdb_id): m for m in rows}

    out: list[dict] = []
    seen: set[tuple] = set()
    for r in raw:
        mt, tid = r.get("media_type"), r.get("id")
        if mt not in ("movie", "tv") or not tid or (mt, tid) in seen:
            continue
        seen.add((mt, tid))
        item = locals_.get((mt, tid))
        if item is not None:
            card = serialize_item(item, subs, country)
            card["local"] = True
            card["action"] = {"type": "title", "title_id": item.id}
        else:
            date = r.get("release_date") or r.get("first_air_date") or ""
            card = {
                "local": False, "media_type": mt, "tmdb_id": tid, "id": None,
                "title": r.get("title") or r.get("name") or "Untitled",
                "year": int(date[:4]) if date[:4].isdigit() else None,
                "poster": poster_url(r.get("poster_path")),
                "rating": r.get("vote_average"), "genres": [],
                "owned": False, "unlock_service": None, "badges": [],
                "action": {"type": "import", "media_type": mt, "tmdb_id": tid},
            }
        card["hint"] = ""
        if r.get("_role"):
            card["role"] = r["_role"]
        out.append(card)
    return out


PROVIDER_ENRICH_CAP = 30  # max not-yet-imported cards to look up availability for


async def enrich_discovery_availability(db: Session, api_key: str | None,
                                        cards: list[dict], country: str) -> None:
    """Fill "where it streams" badges for not-yet-imported discovery cards from
    TMDB watch-providers (the same data an import would store), so every card —
    not just in-catalog ones — shows service logos, and ownership is accurate.
    Concurrent + capped; provider data is cached ~6h upstream."""
    from app.services.search import _badges_from_providers

    targets = [c for c in cards if not c["local"] and c.get("tmdb_id")][:PROVIDER_ENRICH_CAP]
    if not api_key or not targets:
        return
    services_by_key = {s.key: s for s in db.scalars(select(Service)).all()}
    subs_ids = subscribed_service_ids(db)
    subs_keys = {s.key for s in services_by_key.values() if s.id in subs_ids}
    client = TMDBClient(api_key)
    sem = asyncio.Semaphore(8)

    async def one(card: dict) -> None:
        async with sem:
            try:
                providers = await client.watch_providers(card["media_type"], card["tmdb_id"])
            except Exception:
                return
        badges = _badges_from_providers(providers, card["title"], [country], subs_keys, services_by_key)
        if badges:
            card["badges"] = badges
            card["owned"] = any(b["owned"] for b in badges)

    await asyncio.gather(*(one(c) for c in targets))


async def similar_titles(db: Session, item_id: int, api_key: str | None,
                         country: str, limit: int = 18) -> list[dict]:
    """"More like this" for a title, resolved to discovery cards with availability."""
    item = db.get(MediaItem, item_id)
    if item is None or not api_key or item.tmdb_id is None:
        return []
    try:
        recs = await TMDBClient(api_key).recommendations(item.media_type, item.tmdb_id)
    except Exception as exc:
        logger.debug("recommendations fetch failed for %s: %s", item_id, exc)
        return []
    cards = resolve_discovery_cards(db, recs[:limit], country)
    await enrich_discovery_availability(db, api_key, cards, country)
    return cards


async def person_page(db: Session, person_id: int, api_key: str | None,
                      country: str, limit: int = 30) -> dict | None:
    """A person's profile + filmography as discovery cards. Acting roles and
    directing/writing/creator credits, most-recent first, deduped."""
    if not api_key:
        return None
    try:
        data = await TMDBClient(api_key).person(person_id)
    except Exception as exc:
        logger.debug("person fetch failed for %s: %s", person_id, exc)
        return None
    credits = data.get("combined_credits") or {}
    raw: list[dict] = []
    for c in credits.get("cast", []):
        raw.append({**c, "_role": c.get("character") or None})
    for c in credits.get("crew", []):
        if c.get("job") in ("Director", "Writer", "Creator", "Executive Producer"):
            raw.append({**c, "_role": c.get("job")})
    # Most recent first; undated (unreleased) sink to the bottom.
    raw.sort(key=lambda r: (r.get("release_date") or r.get("first_air_date") or ""), reverse=True)
    cards = resolve_discovery_cards(db, raw[: limit * 2], country)[:limit]
    await enrich_discovery_availability(db, api_key, cards, country)
    return {
        "id": person_id,
        "name": data.get("name") or "Unknown",
        "profile": poster_url(data.get("profile_path"), "w185"),
        "known_for": data.get("known_for_department"),
        "biography": (data.get("biography") or "").strip() or None,
        "credits": cards,
    }


def build_title(db: Session, item_id: int, country: str,
                all_countries: list[str] | None = None) -> dict | None:
    from app.services import playback as playback_service

    item = db.get(MediaItem, item_id, options=[
        selectinload(MediaItem.availabilities).selectinload(Availability.service)])
    if item is None:
        return None
    subs = subscribed_service_ids(db)
    if all_countries and len(all_countries) > 1:
        data = serialize_item_multi(item, subs, all_countries)
    else:
        data = serialize_item(item, subs, country)
    data["overview"] = item.overview
    data["runtime_minutes"] = item.runtime_minutes
    data["country"] = country
    data["on_your_services"] = [b for b in data["badges"] if b["owned"]]
    data["elsewhere"] = [b for b in data["badges"] if not b["owned"]]
    # Movies/TV play = deep links only; DRM never gets an in-app engine.
    data["play"] = playback_service.video_options(data["badges"])
    data["trailer_youtube_id"] = item.extra.get("trailer_youtube_id")
    data["ratings"] = item.extra.get("ratings") or {}  # imdb/rt/metacritic (OMDb)
    data["keywords"] = item.extra.get("keywords") or []  # tags (M7)
    data["cast"] = item.extra.get("cast") or []
    # Either kind of saved row lights the button — you don't care whether a
    # title reached your list by import or by hand, only that it's on it.
    from app.models import LibraryEntry

    data["in_watchlist"] = bool(db.scalar(
        select(LibraryEntry.id).where(
            LibraryEntry.media_item_id == item.id,
            LibraryEntry.entry_type.in_(["watchlist", WATCHLIST_MANUAL])).limit(1)))
    # Overseerr/Jellyseerr link for people who self-host a request pipeline.
    # Both are TMDB-keyed like us, so this lands on the exact title — unlike the
    # service deep links, which can only aim at a search page. The client shows
    # it only when nothing on your own services carries the title.
    seerr = settings_store.get_setting(db, "overseerr_url")
    data["request_url"] = (f"{seerr}/{item.media_type}/{item.tmdb_id}"
                           if seerr and item.tmdb_id else None)
    return data
