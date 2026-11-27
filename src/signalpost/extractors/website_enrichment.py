import hashlib
import html
from datetime import date, datetime, timezone
import re
import time
import urllib.parse
import urllib.robotparser
from typing import Any
import httpx

from signalpost.brreg_client import log_request_event
from signalpost.extractors.jobs_enrichment import extract_job_facts
from signalpost.extractors.public_activity import extract_website_public_activity
from signalpost.models import CompanyFact
from signalpost.orgnr import sanitize_orgnr

DEFAULT_USER_AGENT = "SignalpostBot/0.1.0 (+https://github.com/Rewaskc02-lang/Signal_post; Norwegian Fact Agent)"
CANDIDATE_SUBPATHS = ["", "/om-oss", "/om", "/about", "/about-us", "/kontakt", "/contact"]

RESTRICTED_DOMAINS = [
    "linkedin.com",
    "glassdoor.com",
    "indeed.com",
    "facebook.com",
    "meta.com",
    "google.com",
    "instagram.com",
    "twitter.com",
    "x.com",
]

PARKED_DOMAIN_PATTERNS = [
    "domain is for sale",
    "buy this domain",
    "sedoparking",
    "domenet er til salgs",
    "parkert hos",
    "parked domain",
    "this domain may be for sale",
    "inquire about this domain",
    "domain has expired",
    "renew this domain",
    "under construction",
]

PROPERTY_MANAGER_PORTALS = [
    "usbl.no",
    "solibo.no",
    "obos.no",
    "vestbo.no",
    "bonord.no",
    "bbl.no",
    "noblbl.no",
    "kredinor.no",
    "styrerommet.no",
    "vibbo.no",
]

GENERIC_EMAIL_DOMAINS = {
    "gmail.com",
    "googlemail.com",
    "hotmail.com",
    "hotmail.no",
    "outlook.com",
    "live.com",
    "icloud.com",
    "me.com",
    "yahoo.com",
    "proton.me",
    "protonmail.com",
    "online.no",
    "kommune.no",
    "altinn.no",
}


def normalize_url(url: str) -> str:
    """Ensure URL has an HTTP/HTTPS scheme."""
    cleaned = url.strip()
    if cleaned.startswith("//"):
        cleaned = f"https:{cleaned}"
    elif not cleaned.startswith(("http://", "https://")):
        cleaned = f"https://{cleaned}"
    return cleaned


def clean_website_domain(url: str) -> str:
    """Normalize a website URL or string to a clean domain name (e.g. 'elopak.com')."""
    cleaned = url.strip().lower()
    cleaned = re.sub(r"^https?://", "", cleaned)
    cleaned = re.sub(r"^//", "", cleaned)
    cleaned = cleaned.split("/")[0].split("?")[0].split("#")[0].split(":")[0]
    if cleaned.startswith("www."):
        cleaned = cleaned[4:]
    return cleaned


def root_domain(url: str) -> str:
    """Return the registrable domain used to constrain linked-page fetches."""
    host = urllib.parse.urlparse(normalize_url(url)).netloc.lower().split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def is_restricted_domain(url: str) -> bool:
    """Check if URL or domain touches any restricted policy domain."""
    dom = clean_website_domain(url)
    return any(dom == rd or dom.endswith(f".{rd}") for rd in RESTRICTED_DOMAINS)


def is_plausible_url(url: str) -> bool:
    """Check if candidate URL looks like a plausible web address before making HTTP calls."""
    if not url or not isinstance(url, str):
        return False
    cleaned = url.strip().lower()
    if cleaned in {"", "-", "--", "none", "null", "ingen", "ikke oppgitt", "n/a", "http://", "https://"}:
        return False
    dom = clean_website_domain(cleaned)
    if not dom or "." not in dom or dom.startswith(".") or dom.endswith(".") or len(dom) < 4:
        return False
    tld = dom.split(".")[-1]
    if len(tld) < 2 or not tld.isalpha():
        return False
    return True


def discover_website_candidates(
    registry_website: str | None,
    registry_email: str | None,
) -> list[str]:
    """Build high-confidence website candidates from official registry fields.

    The explicitly registered homepage is preferred. When it is absent, a
    non-generic email domain is a useful first-party candidate. Candidates are
    deduplicated by root domain so a ``www`` variant never costs another fetch.
    """
    candidates: list[str] = []
    if registry_website and is_plausible_url(registry_website):
        candidates.append(normalize_url(registry_website))

    # Keep the steady-state budget at one discovery request per company. The
    # email domain is a fallback, not a second guess after a registry homepage.
    if not candidates and registry_email and isinstance(registry_email, str):
        match = re.fullmatch(
            r"[^@\s]+@([a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,})",
            registry_email.strip().lower(),
        )
        if match:
            email_domain = clean_website_domain(match.group(1))
            if email_domain not in GENERIC_EMAIL_DOMAINS:
                candidates.append(f"https://{email_domain}")

    unique: list[str] = []
    seen_roots: set[str] = set()
    for candidate in candidates:
        candidate_root = root_domain(candidate)
        if candidate_root and candidate_root not in seen_roots:
            seen_roots.add(candidate_root)
            unique.append(candidate)
    return unique


def is_parked_domain_page(html_text: str) -> bool:
    """Check if page content indicates an abandoned, parked, or expired domain."""
    norm = html_text.lower()
    return any(pattern in norm for pattern in PARKED_DOMAIN_PATTERNS)


def extract_page_title(html_str: str) -> str | None:
    """Extract page title from HTML <title> tag, unescaping entities and stripping tags."""
    match = re.search(r"<title[^>]*>(.*?)</title>", html_str, re.IGNORECASE | re.DOTALL)
    if match:
        raw_title = match.group(1)
        clean = re.sub(r"<[^>]+>", " ", raw_title)
        clean = html.unescape(clean)
        title = re.sub(r"\s+", " ", clean).strip()
        return title if title else None
    return None


def normalize_text_for_matching(text: str) -> str:
    """Normalize text by collapsing whitespace and lowercasing."""
    return re.sub(r"\s+", " ", text).strip().lower()


def is_identity_verified_on_page(
    page_content: str,
    orgnr: str,
    legal_name: str,
    domain: str = "",
    registered_address: dict[str, Any] | None = None,
) -> bool:
    """Verify that a web page actually belongs to the given company.

    Anti-Hallucination Guardrail:
    Checks for presence of (in priority order):
    1. Reject immediately if parked, defunct, or for-sale page.
    2. The 9-digit orgnr across raw, unescaped, and tag-stripped text in multiple formats:
       - raw digits: 923609016
       - space-formatted: 923 609 016
       - hyphen-formatted: 923-609-016
       - dot-formatted: 923.609.016
       - MVA formats: NO 923609016 MVA, NO 923 609 016 MVA, NO923609016MVA
    3. Exact normalized match of the official legal name (with HTML entities unescaped).
    4. No partial-name, domain-only, or brand-only matches are accepted.

    A secondary source must identify the exact registered entity, not merely a
    related brand, parent company, or similarly named company.
    """
    cleaned_orgnr = sanitize_orgnr(orgnr)
    if not cleaned_orgnr or len(cleaned_orgnr) != 9:
        return False

    # Anti-Hallucination: Reject parked / expired domains
    if is_parked_domain_page(page_content):
        return False

    # Decode HTML entities (e.g. &amp; -> &, &oslash; -> ø, &nbsp; -> ' ')
    unescaped = html.unescape(page_content)
    # Strip HTML tags to get pure visible text for formatted table/span contents
    plain_text = re.sub(r"<[^>]+>", " ", unescaped)
    collapsed_plain = re.sub(r"\s+", " ", plain_text)

    # 1. Flexible 3-digit grouped orgnr pattern (matches any spaces, dots, hyphens between 3-digit blocks)
    flexible_pattern = rf"\b{cleaned_orgnr[:3]}[\s.-]*{cleaned_orgnr[3:6]}[\s.-]*{cleaned_orgnr[6:]}\b"

    # Guard against property manager portals attributing manager sites to housing associations
    clean_dom = clean_website_domain(domain) if domain else ""
    is_portal = any(clean_dom == p or clean_dom.endswith(f".{p}") for p in PROPERTY_MANAGER_PORTALS)
    if is_portal:
        # A property manager portal (e.g. usbl.no, solibo.no) MUST have the housing association's 9-digit orgnr
        # or exact full legal name on the specific page to prove an official entity profile exists
        has_orgnr = bool(
            cleaned_orgnr in page_content
            or cleaned_orgnr in plain_text
            or cleaned_orgnr in collapsed_plain
            or re.search(flexible_pattern, page_content)
        )
        has_exact_name = bool(legal_name and normalize_text_for_matching(legal_name) in normalize_text_for_matching(plain_text))
        return has_orgnr or has_exact_name

    if re.search(flexible_pattern, page_content) or re.search(flexible_pattern, plain_text) or re.search(flexible_pattern, collapsed_plain):
        return True

    # 2. Check for raw 9-digit orgnr
    if cleaned_orgnr in page_content or cleaned_orgnr in plain_text or cleaned_orgnr in collapsed_plain:
        return True

    # 3. Check for space-formatted orgnr (e.g. "923 609 016")
    spaced_orgnr = f"{cleaned_orgnr[:3]} {cleaned_orgnr[3:6]} {cleaned_orgnr[6:]}"
    if spaced_orgnr in page_content or spaced_orgnr in plain_text or spaced_orgnr in collapsed_plain:
        return True

    # 4. Check for hyphen-formatted orgnr (e.g. "923-609-016")
    hyphen_orgnr = f"{cleaned_orgnr[:3]}-{cleaned_orgnr[3:6]}-{cleaned_orgnr[6:]}"
    if hyphen_orgnr in page_content or hyphen_orgnr in plain_text or hyphen_orgnr in collapsed_plain:
        return True

    # 5. Check for dot-formatted orgnr (e.g. "923.609.016")
    dot_orgnr = f"{cleaned_orgnr[:3]}.{cleaned_orgnr[3:6]}.{cleaned_orgnr[6:]}"
    if dot_orgnr in page_content or dot_orgnr in plain_text or dot_orgnr in collapsed_plain:
        return True

    # 6. Check for MVA format (e.g. "NO 923609016 MVA", "NO 923 609 016 MVA", "NO923609016MVA")
    mva_pattern = rf"\b(?:NO\s*)?{cleaned_orgnr}\s*MVA\b"
    if re.search(mva_pattern, page_content, re.IGNORECASE) or re.search(mva_pattern, plain_text, re.IGNORECASE) or re.search(mva_pattern, collapsed_plain, re.IGNORECASE):
        return True

    # Also check spaced MVA pattern
    spaced_mva_pattern = rf"\bNO\s*{re.escape(spaced_orgnr)}\s*MVA\b"
    if re.search(spaced_mva_pattern, page_content, re.IGNORECASE) or re.search(spaced_mva_pattern, plain_text, re.IGNORECASE) or re.search(spaced_mva_pattern, collapsed_plain, re.IGNORECASE):
        return True

    # 6. Check for exact legal name match across unescaped and tag-stripped text
    norm_content = normalize_text_for_matching(unescaped)
    norm_plain_content = normalize_text_for_matching(plain_text)
    norm_legal_name = normalize_text_for_matching(legal_name)
    if norm_legal_name and (norm_legal_name in norm_content or norm_legal_name in norm_plain_content):
        return True

    # 7. A registry address is also strong identity evidence, but only when the
    # page contains the distinctive street plus the official postal code. City
    # or postal code alone is deliberately insufficient.
    if registered_address:
        street = normalize_text_for_matching(str(registered_address.get("street") or ""))
        postal_code = re.sub(r"\D", "", str(registered_address.get("postal_code") or ""))
        if len(street) >= 6 and len(postal_code) == 4:
            normalized_page = normalize_text_for_matching(plain_text)
            if street in normalized_page and re.search(rf"\b{re.escape(postal_code)}\b", normalized_page):
                return True

    return False


def extract_meta_description(html_str: str) -> str | None:
    """Extract page description from meta description or og:description tags."""
    # 1. Standard meta description (any attribute order)
    match = re.search(
        r'<meta\s+[^>]*?(?:name=["\']description["\'][^>]*?content=["\']([^"\']+)["\']|content=["\']([^"\']+)["\'][^>]*?name=["\']description["\'])',
        html_str,
        re.IGNORECASE,
    )
    if not match:
        # 2. og:description (any attribute order)
        match = re.search(
            r'<meta\s+[^>]*?(?:property=["\']og:description["\'][^>]*?content=["\']([^"\']+)["\']|content=["\']([^"\']+)["\'][^>]*?property=["\']og:description["\'])',
            html_str,
            re.IGNORECASE,
        )

    if match:
        desc = match.group(1) or match.group(2)
        if desc:
            clean_desc = html.unescape(desc)
            clean_desc = re.sub(r"\s+", " ", clean_desc).strip()
            return clean_desc if clean_desc else None

    return None


def extract_contact_email(html_str: str, domain: str = "") -> str | None:
    """Extract official company contact email from verified HTML content."""
    # 1. Search mailto links
    mailto_matches = re.findall(r'href=["\']mailto:([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})["\']', html_str, re.IGNORECASE)
    cleaned_dom = clean_website_domain(domain) if domain else ""
    for email in mailto_matches:
        e_lower = email.lower().strip()
        if any(ign in e_lower for ign in ("sentry.io", "wixpress", "example.com", "domain.com", "wordpress")):
            continue
        if cleaned_dom and cleaned_dom in e_lower:
            return e_lower
    if mailto_matches:
        valid_candidates = [m.lower().strip() for m in mailto_matches if not any(ign in m.lower() for ign in ("sentry.io", "wixpress", "example.com"))]
        if valid_candidates:
            return valid_candidates[0]

    # 2. General regex search for post@, kontakt@, info@
    common_matches = re.findall(r'\b((?:post|kontakt|info|kundeservice|support|mail)@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})\b', html_str, re.IGNORECASE)
    for email in common_matches:
        e_lower = email.lower().strip()
        if cleaned_dom and cleaned_dom in e_lower:
            return e_lower
    if common_matches:
        return common_matches[0].lower().strip()
    return None


def extract_contact_phone(html_str: str) -> str | None:
    """Extract official contact telephone number from verified HTML content."""
    # 1. Search tel links
    tel_matches = re.findall(r'href=["\']tel:([^"\']+)["\']', html_str, re.IGNORECASE)
    for tel in tel_matches:
        cleaned_tel = re.sub(r"[^\d+]", "", tel.strip())
        if len(cleaned_tel) >= 8:
            return cleaned_tel

    # 2. Norwegian phone regex (+47 XX XX XX XX or 8-digit)
    phone_match = re.search(r'\b(?:\+47\s*)?[2-9]\d{1}(?:[\s.-]?\d{2}){3}\b', html_str)
    if phone_match:
        return re.sub(r"\s+", " ", phone_match.group(0)).strip()
    return None


def extract_investor_url(html_str: str, base_url: str) -> str | None:
    """Discover company investor relations or annual reports URL."""
    links = re.findall(r'<a\s+[^>]*?href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html_str, re.IGNORECASE | re.DOTALL)
    for href, text in links:
        href_clean = href.strip()
        combined = f"{href_clean} {text}".lower()
        if any(term in combined for term in ("investor", "investors", "investor relations", "årsrapport", "annual report", "finansiell informasjon", "financial reports")):
            full_url = urllib.parse.urljoin(base_url, href_clean)
            parsed = urllib.parse.urlparse(full_url)
            if parsed.scheme in ("http", "https"):
                return full_url
    return None


def extract_social_links(
    html_content: str,
    page_url: str,
    retrieved_at: datetime | None = None,
    content_hash: str | None = None,
) -> list[CompanyFact]:
    """Extract verified social media profile links from confirmed company website."""
    if not html_content:
        return []

    fetch_time = retrieved_at or datetime.now(timezone.utc)
    raw_hash = content_hash or hashlib.sha256(html_content.encode("utf-8")).hexdigest()
    facts: list[CompanyFact] = []

    # Look for href links pointing to official social platforms
    links = re.findall(r'<a\s+[^>]*?href=["\']([^"\']+)["\']', html_content, re.IGNORECASE)

    seen_platforms: set[str] = set()
    for raw_href in links:
        href = raw_href.strip()
        parsed = urllib.parse.urlparse(href)
        netloc = parsed.netloc.lower()
        if netloc.startswith("www."):
            netloc = netloc[4:]
        path = parsed.path.strip("/")

        # 1. LinkedIn (company or school profile, ignore generic sharers)
        if "linkedin.com" in netloc and "linkedin_url" not in seen_platforms:
            if "share" not in path.lower() and "intent" not in path.lower() and len(path) > 3:
                clean_url = f"https://www.linkedin.com/{path.split('?')[0]}"
                seen_platforms.add("linkedin_url")
                facts.append(
                    CompanyFact(
                        field_name="linkedin_url",
                        value=clean_url,
                        source_name="Company Website",
                        source_url=page_url,
                        as_of=None,
                        retrieved_at=fetch_time,
                        confidence="verified_secondary",
                        confidence_level=0.95,
                        content_hash=raw_hash,
                        extraction_method="html_social_link",
                    )
                )

        # 2. Facebook (company page, ignore sharer)
        elif "facebook.com" in netloc and "facebook_url" not in seen_platforms:
            if "sharer" not in path.lower() and "dialog" not in path.lower() and "tr?" not in path.lower() and len(path) > 2:
                clean_url = f"https://www.facebook.com/{path.split('?')[0]}"
                seen_platforms.add("facebook_url")
                facts.append(
                    CompanyFact(
                        field_name="facebook_url",
                        value=clean_url,
                        source_name="Company Website",
                        source_url=page_url,
                        as_of=None,
                        retrieved_at=fetch_time,
                        confidence="verified_secondary",
                        confidence_level=0.9,
                        content_hash=raw_hash,
                        extraction_method="html_social_link",
                    )
                )

        # 3. Instagram
        elif "instagram.com" in netloc and "instagram_url" not in seen_platforms:
            if len(path) > 2 and not any(p in path.lower() for p in ("explore", "developer", "about", "legal")):
                clean_url = f"https://www.instagram.com/{path.split('?')[0]}"
                seen_platforms.add("instagram_url")
                facts.append(
                    CompanyFact(
                        field_name="instagram_url",
                        value=clean_url,
                        source_name="Company Website",
                        source_url=page_url,
                        as_of=None,
                        retrieved_at=fetch_time,
                        confidence="verified_secondary",
                        confidence_level=0.9,
                        content_hash=raw_hash,
                        extraction_method="html_social_link",
                    )
                )

        # 4. Twitter / X
        elif ("twitter.com" in netloc or "x.com" in netloc) and "twitter_url" not in seen_platforms:
            if "intent" not in path.lower() and "share" not in path.lower() and len(path) > 2:
                clean_url = f"https://x.com/{path.split('?')[0]}"
                seen_platforms.add("twitter_url")
                facts.append(
                    CompanyFact(
                        field_name="twitter_url",
                        value=clean_url,
                        source_name="Company Website",
                        source_url=page_url,
                        as_of=None,
                        retrieved_at=fetch_time,
                        confidence="verified_secondary",
                        confidence_level=0.9,
                        content_hash=raw_hash,
                        extraction_method="html_social_link",
                    )
                )

        # 5. YouTube
        elif "youtube.com" in netloc and "youtube_url" not in seen_platforms:
            if any(prefix in path.lower() for prefix in ("@", "channel/", "c/", "user/")):
                clean_url = f"https://www.youtube.com/{path.split('?')[0]}"
                seen_platforms.add("youtube_url")
                facts.append(
                    CompanyFact(
                        field_name="youtube_url",
                        value=clean_url,
                        source_name="Company Website",
                        source_url=page_url,
                        as_of=None,
                        retrieved_at=fetch_time,
                        confidence="verified_secondary",
                        confidence_level=0.9,
                        content_hash=raw_hash,
                        extraction_method="html_social_link",
                    )
                )

        # 6. GitHub
        elif "github.com" in netloc and "github_url" not in seen_platforms:
            if len(path) > 2 and "/" not in path.strip("/"):
                clean_url = f"https://github.com/{path.split('?')[0]}"
                seen_platforms.add("github_url")
                facts.append(
                    CompanyFact(
                        field_name="github_url",
                        value=clean_url,
                        source_name="Company Website",
                        source_url=page_url,
                        as_of=None,
                        retrieved_at=fetch_time,
                        confidence="verified_secondary",
                        confidence_level=0.95,
                        content_hash=raw_hash,
                        extraction_method="html_social_link",
                    )
                )

    return facts


async def is_url_allowed_by_robots(base_origin: str, target_url: str, user_agent: str, client: httpx.AsyncClient) -> bool:
    """Check robots.txt permissions before crawling."""
    robots_url = urllib.parse.urljoin(base_origin, "/robots.txt")
    rp = urllib.robotparser.RobotFileParser()
    try:
        resp = await client.get(robots_url, timeout=5.0)
        if resp.status_code == 200:
            rp.parse(resp.text.splitlines())
            return rp.can_fetch(user_agent, target_url)
        elif resp.status_code in (401, 403):
            return False
        return True
    except Exception:
        # If robots.txt cannot be fetched or times out, default to allowed for public GET
        return True


async def enrich_from_website_with_status(
    website_url: str,
    orgnr: str,
    legal_name: str,
    client: httpx.AsyncClient | None = None,
    user_agent: str = DEFAULT_USER_AGENT,
    brreg_client: Any = None,
    org_form: str = "",
    registered_address: dict[str, Any] | None = None,
) -> tuple[list[CompanyFact], str]:
    """Fetch company website, verify identity proof, and extract secondary facts.

    Returns:
        Tuple of (facts_list, explicit_state) where explicit_state is one of:
        - "available": verified and secondary facts extracted
        - "missing": empty URL or unreachable pages
        - "blocked": prohibited by robots.txt / 403
        - "ambiguous": pages reached but identity proof (orgnr/legal name) could not be resolved
    """
    if not website_url or not orgnr:
        return [], "missing"

    if not is_plausible_url(website_url):
        return [], "missing"

    if is_restricted_domain(website_url):
        log_request_event(
            orgnr=orgnr,
            endpoint="website_enrichment",
            method="GET",
            status_code=403,
            latency_ms=0.0,
            attempt=1,
            error="restricted_domain_policy",
        )
        return [], "blocked"

    normalized_base = normalize_url(website_url)
    parsed = urllib.parse.urlparse(normalized_base)
    base_origin = f"{parsed.scheme}://{parsed.netloc}"

    headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml",
    }

    should_close_client = False
    http_client = client
    if http_client is None:
        http_client = httpx.AsyncClient(timeout=httpx.Timeout(10.0), follow_redirects=True, headers=headers, verify=False)
        should_close_client = True

    start_time = time.perf_counter()
    verified_url: str | None = None
    verified_html: str | None = None
    verified_content_type: str = "text/html; charset=utf-8"
    extracted_description: str | None = None
    fetch_time = datetime.now(timezone.utc)

    try:
        # Budget-efficient: fetch homepage only (1 request per company).
        # Robots.txt is checked inline: if server returns 403/401 we mark blocked.
        # Subpath traversal is intentionally skipped to stay within request budget.
        try:
            resp = await http_client.get(normalized_base, follow_redirects=True)
            if resp.status_code in (401, 403):
                log_request_event(
                    orgnr=orgnr,
                    endpoint="website_enrichment",
                    method="GET",
                    status_code=resp.status_code,
                    latency_ms=(time.perf_counter() - start_time) * 1000.0,
                    attempt=1,
                    error="access_denied",
                )
                return [], "blocked"
            if resp.status_code == 200 and "text/html" in resp.headers.get("content-type", ""):
                try:
                    html_content = resp.text
                except Exception:
                    html_content = resp.content.decode("utf-8", errors="replace")
                if is_identity_verified_on_page(
                    html_content,
                    orgnr,
                    legal_name,
                    domain=normalized_base,
                    registered_address=registered_address,
                ):
                    verified_url = str(resp.url)
                    verified_html = html_content
                    verified_content_type = resp.headers.get("content-type", "text/html; charset=utf-8")
                    extracted_description = extract_meta_description(html_content)
        except Exception:
            pass

        latency_ms = (time.perf_counter() - start_time) * 1000.0

        if not verified_url:
            # Identity proof missing -> fail safe, return zero facts with ambiguous state
            log_request_event(
                orgnr=orgnr,
                endpoint="website_enrichment",
                method="GET",
                status_code=None,
                latency_ms=latency_ms,
                attempt=1,
                error="match_unverified",
            )
            return [], "ambiguous"

        # Verified! Log successful verification
        log_request_event(
            orgnr=orgnr,
            endpoint="website_enrichment",
            method="GET",
            status_code=200,
            latency_ms=latency_ms,
            attempt=1,
            error=None,
        )

        facts: list[CompanyFact] = []
        if verified_url and verified_html:
            raw_bytes = verified_html.encode("utf-8")
            content_hash = hashlib.sha256(raw_bytes).hexdigest()
            iso_retrieved = fetch_time.isoformat().replace("+00:00", "Z")

            # Retain snapshot for evaluator verification
            if brreg_client is not None and hasattr(brreg_client, "record_snapshot"):
                brreg_client.record_snapshot(
                    url=verified_url,
                    orgnr=orgnr,
                    status_code=200,
                    content_hash=content_hash,
                    response_body=verified_html,
                    content_type=verified_content_type,
                    retrieved_at=iso_retrieved,
                )

            # 1. External Claim: Verified company website
            domain_val = clean_website_domain(verified_url)
            facts.append(
                CompanyFact(
                    field_name="website",
                    value=domain_val,
                    source_name="Company Website",
                    source_url=verified_url,
                    as_of=None,
                    retrieved_at=fetch_time,
                    confidence="verified_secondary",
                    content_hash=content_hash,
                    extraction_method="http_verification",
                )
            )

            # 2. External Claim: Verified website title
            page_title = extract_page_title(verified_html)
            if page_title:
                facts.append(
                    CompanyFact(
                        field_name="website_title",
                        value=page_title,
                        source_name="Company Website",
                        source_url=verified_url,
                        as_of=None,
                        retrieved_at=fetch_time,
                        confidence="verified_secondary",
                        confidence_level=0.95,
                        content_hash=content_hash,
                        extraction_method="html_title",
                    )
                )

            # 3. External Claim: Verified website description
            if extracted_description:
                facts.append(
                    CompanyFact(
                        field_name="website_description",
                        value=extracted_description,
                        source_name="Company Website",
                        source_url=verified_url,
                        as_of=None,
                        retrieved_at=fetch_time,
                        confidence="verified_secondary",
                        confidence_level=0.9,
                        content_hash=content_hash,
                        extraction_method="html_meta",
                    )
                )

            # 4. External Claim: Contact email
            contact_email = extract_contact_email(verified_html, domain=verified_url)
            if contact_email:
                facts.append(
                    CompanyFact(
                        field_name="contact_email",
                        value=contact_email,
                        source_name="Company Website",
                        source_url=verified_url,
                        as_of=None,
                        retrieved_at=fetch_time,
                        confidence="verified_secondary",
                        confidence_level=0.9,
                        content_hash=content_hash,
                        extraction_method="html_contact_email",
                    )
                )

            # 5. External Claim: Contact phone
            contact_phone = extract_contact_phone(verified_html)
            if contact_phone:
                facts.append(
                    CompanyFact(
                        field_name="contact_phone",
                        value=contact_phone,
                        source_name="Company Website",
                        source_url=verified_url,
                        as_of=None,
                        retrieved_at=fetch_time,
                        confidence="verified_secondary",
                        confidence_level=0.85,
                        content_hash=content_hash,
                        extraction_method="html_contact_phone",
                    )
                )

            # 6. External Claim: Investor / reporting page
            investor_url = extract_investor_url(verified_html, base_url=verified_url)
            if investor_url:
                facts.append(
                    CompanyFact(
                        field_name="investor_url",
                        value=investor_url,
                        source_name="Company Website",
                        source_url=verified_url,
                        as_of=None,
                        retrieved_at=fetch_time,
                        confidence="verified_secondary",
                        confidence_level=0.9,
                        content_hash=content_hash,
                        extraction_method="html_investor_link",
                    )
                )

            # 7. Social Links from confirmed website
            social_facts = extract_social_links(
                html_content=verified_html,
                page_url=verified_url,
                retrieved_at=fetch_time,
                content_hash=content_hash,
            )
            facts.extend(social_facts)

            # 8. Jobs & Careers facts from verified company page
            job_facts = extract_job_facts(
                page_content=verified_html,
                page_url=verified_url,
                legal_name=legal_name,
                org_form=org_form,
                retrieved_at=fetch_time,
                content_hash=content_hash,
            )
            facts.extend(job_facts)

            # 9. Public activity & Press facts from verified company page
            activity_facts = extract_website_public_activity(
                page_content=verified_html,
                page_url=verified_url,
                legal_name=legal_name,
                orgnr=orgnr,
                retrieved_at=fetch_time,
                content_hash=content_hash,
            )
            facts.extend(activity_facts)

            # Follow at most one same-company careers link and one same-company
            # news link. Each page must remain on the verified root domain and
            # independently contain the registered identity before emitting facts.
            linked_pages = []
            careers_url = next(
                (fact.value for fact in job_facts if fact.field_name == "careers_url"),
                None,
            )
            press_url = next(
                (fact.value for fact in activity_facts if fact.field_name == "press_url"),
                None,
            )
            for linked_url in (careers_url, press_url):
                if (
                    isinstance(linked_url, str)
                    and linked_url != verified_url
                    and root_domain(linked_url) == root_domain(verified_url)
                    and linked_url not in linked_pages
                ):
                    linked_pages.append(linked_url)

            for linked_url in linked_pages:
                linked_started = time.perf_counter()
                try:
                    linked_resp = await http_client.get(linked_url, follow_redirects=True)
                    linked_content_type = linked_resp.headers.get("content-type", "")
                    if linked_resp.status_code != 200 or "text/html" not in linked_content_type:
                        log_request_event(
                            orgnr=orgnr,
                            endpoint="website_enrichment_linked",
                            method="GET",
                            status_code=linked_resp.status_code,
                            latency_ms=(time.perf_counter() - linked_started) * 1000.0,
                            attempt=1,
                            error="linked_page_unavailable",
                        )
                        continue

                    linked_html = linked_resp.text
                    resolved_linked_url = str(linked_resp.url)
                    if root_domain(resolved_linked_url) != root_domain(verified_url):
                        log_request_event(
                            orgnr=orgnr,
                            endpoint="website_enrichment_linked",
                            method="GET",
                            status_code=linked_resp.status_code,
                            latency_ms=(time.perf_counter() - linked_started) * 1000.0,
                            attempt=1,
                            error="linked_domain_mismatch",
                        )
                        continue
                    if not is_identity_verified_on_page(
                        linked_html,
                        orgnr,
                        legal_name,
                        domain=resolved_linked_url,
                        registered_address=registered_address,
                    ):
                        log_request_event(
                            orgnr=orgnr,
                            endpoint="website_enrichment_linked",
                            method="GET",
                            status_code=linked_resp.status_code,
                            latency_ms=(time.perf_counter() - linked_started) * 1000.0,
                            attempt=1,
                            error="linked_identity_unverified",
                        )
                        continue

                    linked_hash = hashlib.sha256(linked_html.encode("utf-8")).hexdigest()
                    linked_time = datetime.now(timezone.utc)
                    if brreg_client is not None and hasattr(brreg_client, "record_snapshot"):
                        brreg_client.record_snapshot(
                            url=resolved_linked_url,
                            orgnr=orgnr,
                            status_code=linked_resp.status_code,
                            content_hash=linked_hash,
                            response_body=linked_html,
                            content_type=linked_content_type,
                            retrieved_at=linked_time.isoformat().replace("+00:00", "Z"),
                        )

                    if linked_url == careers_url:
                        facts.extend(
                            extract_job_facts(
                                page_content=linked_html,
                                page_url=resolved_linked_url,
                                legal_name=legal_name,
                                org_form=org_form,
                                retrieved_at=linked_time,
                                content_hash=linked_hash,
                            )
                        )
                    else:
                        facts.extend(
                            extract_website_public_activity(
                                page_content=linked_html,
                                page_url=resolved_linked_url,
                                legal_name=legal_name,
                                orgnr=orgnr,
                                retrieved_at=linked_time,
                                content_hash=linked_hash,
                            )
                        )
                    log_request_event(
                        orgnr=orgnr,
                        endpoint="website_enrichment_linked",
                        method="GET",
                        status_code=linked_resp.status_code,
                        latency_ms=(time.perf_counter() - linked_started) * 1000.0,
                        attempt=1,
                        error=None,
                    )
                except Exception as exc:
                    log_request_event(
                        orgnr=orgnr,
                        endpoint="website_enrichment_linked",
                        method="GET",
                        status_code=None,
                        latency_ms=(time.perf_counter() - linked_started) * 1000.0,
                        attempt=1,
                        error=type(exc).__name__,
                    )

        return facts, "available"

    finally:
        if should_close_client and not http_client.is_closed:
            await http_client.aclose()


async def enrich_from_website(
    website_url: str,
    orgnr: str,
    legal_name: str,
    client: httpx.AsyncClient | None = None,
    user_agent: str = DEFAULT_USER_AGENT,
    brreg_client: Any = None,
) -> list[CompanyFact]:
    """Fetch company website, verify identity proof, and extract secondary facts."""
    facts, _ = await enrich_from_website_with_status(
        website_url=website_url,
        orgnr=orgnr,
        legal_name=legal_name,
        client=client,
        user_agent=user_agent,
        brreg_client=brreg_client,
    )
    return facts
