"""Unit tests for website enrichment and anti-hallucination verification."""

import pytest
import respx

from signalpost.extractors.website_enrichment import (
    discover_website_candidates,
    enrich_from_website,
    is_identity_verified_on_page,
)


def test_discover_website_candidates_prefers_registry_then_email_domain() -> None:
    assert discover_website_candidates(
        registry_website="www.example.no",
        registry_email="post@example.no",
    ) == ["https://www.example.no"]


def test_discover_website_candidates_rejects_mail_providers_and_bad_addresses() -> None:
    assert discover_website_candidates(None, "owner@gmail.com") == []
    assert discover_website_candidates(None, "not-an-email") == []
    assert discover_website_candidates(None, "post@kommune.no") == []


def test_identity_can_be_verified_by_registered_address() -> None:
    address = {
        "street": "Dronning Eufemias gate 16",
        "postal_code": "0191",
        "city": "Oslo",
    }
    page = "<footer>Dronning Eufemias gate 16, 0191 Oslo</footer>"
    assert is_identity_verified_on_page(
        page,
        "923609016",
        "EQUINOR ASA",
        registered_address=address,
    )


def test_identity_rejects_address_with_only_city_or_postcode() -> None:
    address = {
        "street": "Dronning Eufemias gate 16",
        "postal_code": "0191",
        "city": "Oslo",
    }
    assert not is_identity_verified_on_page(
        "We serve customers throughout 0191 Oslo.",
        "923609016",
        "EQUINOR ASA",
        registered_address=address,
    )


def test_is_identity_verified_on_page() -> None:
    orgnr = "923609016"
    legal_name = "EQUINOR ASA"

    # 1. Matches raw 9 digits
    assert is_identity_verified_on_page("Welcome to our site. Org nr: 923609016.", orgnr, legal_name) is True

    # 2. Matches spaced format
    assert is_identity_verified_on_page("Org.nr: 923 609 016 MVA", orgnr, legal_name) is True

    # 3. Matches MVA format
    assert is_identity_verified_on_page("Foretaksregisteret: NO 923609016 MVA", orgnr, legal_name) is True

    # 4. Matches exact legal name (case-insensitive)
    assert is_identity_verified_on_page("Copyright 2026 Equinor ASA. All rights reserved.", orgnr, legal_name) is True

    # 5. Fails when neither matches
    assert is_identity_verified_on_page("Welcome to Acme Corp. Call us at 12345.", orgnr, legal_name) is False

    # 6. Fails with different company name
    assert is_identity_verified_on_page("Telenor ASA is a great company.", orgnr, legal_name) is False


@pytest.mark.asyncio
async def test_enrich_from_website_verified_extracts_description(capsys: pytest.CaptureFixture[str]) -> None:
    website = "https://www.equinor.com"
    orgnr = "923609016"
    legal_name = "EQUINOR ASA"

    html = """
    <!DOCTYPE html>
    <html>
    <head>
        <meta name="description" content="Equinor is an international energy company committed to long-term value creation.">
    </head>
    <body>
        <h1>Welcome</h1>
        <footer>Org.nr: 923 609 016</footer>
    </body>
    </html>
    """

    with respx.mock() as respx_mock:
        # Mock homepage only (no robots.txt precheck in new implementation)
        respx_mock.get(website).respond(status_code=200, text=html, headers={"content-type": "text/html"})

        facts = await enrich_from_website(website, orgnr, legal_name)

    facts_by_field = {f.field_name: f for f in facts}
    assert "website" in facts_by_field
    assert facts_by_field["website"].value == "equinor.com"
    assert facts_by_field["website"].source_name == "Company Website"
    assert facts_by_field["website"].source_url == website
    assert facts_by_field["website"].confidence == "verified_secondary"

    assert "website_description" in facts_by_field
    assert facts_by_field["website_description"].value == "Equinor is an international energy company committed to long-term value creation."
    assert facts_by_field["website_description"].confidence == "verified_secondary"
    assert facts_by_field["website_description"].source_name == "Company Website"
    assert facts_by_field["website_description"].source_url == website


@pytest.mark.asyncio
async def test_enrich_from_website_unverified_returns_zero_facts(capsys: pytest.CaptureFixture[str]) -> None:
    website = "https://www.random-blog.com"
    orgnr = "923609016"
    legal_name = "EQUINOR ASA"

    unrelated_html = """
    <!DOCTYPE html>
    <html>
    <head><meta name="description" content="A random personal blog about cooking."></head>
    <body><h1>Cooking recipes</h1></body>
    </html>
    """

    with respx.mock(assert_all_called=False) as respx_mock:
        respx_mock.get(website).respond(status_code=200, text=unrelated_html, headers={"content-type": "text/html"})

        facts = await enrich_from_website(website, orgnr, legal_name)

    # ANTI-HALLUCINATION GUARANTEE: Must return 0 facts when identity cannot be verified
    assert len(facts) == 0

    captured = capsys.readouterr()
    assert "match_unverified" in captured.out


@pytest.mark.asyncio
async def test_enrich_from_website_respects_blocked_homepage() -> None:
    """If the server returns 403 on the homepage, website is marked blocked."""
    website = "https://www.secret-site.com"
    orgnr = "923609016"
    legal_name = "EQUINOR ASA"

    with respx.mock() as respx_mock:
        respx_mock.get(website).respond(status_code=403)

        facts = await enrich_from_website(website, orgnr, legal_name)

    assert len(facts) == 0


@pytest.mark.asyncio
async def test_enrich_from_website_with_status_explicit_states() -> None:
    from signalpost.extractors.website_enrichment import enrich_from_website_with_status

    orgnr = "923609016"
    legal_name = "EQUINOR ASA"

    # 1. Blocked via 403 on homepage
    with respx.mock() as respx_mock:
        respx_mock.get("https://www.blocked.com").respond(status_code=403)
        facts, status = await enrich_from_website_with_status("https://www.blocked.com", orgnr, legal_name)
    assert len(facts) == 0
    assert status == "blocked"

    # 2. Ambiguous (no identity proof found on homepage)
    with respx.mock() as respx_mock:
        respx_mock.get("https://www.ambiguous.com").respond(status_code=200, text="<html>No proof</html>", headers={"content-type": "text/html"})
        facts, status = await enrich_from_website_with_status("https://www.ambiguous.com", orgnr, legal_name)
    assert len(facts) == 0
    assert status == "ambiguous"

    # 3. Available (verified with content hash)
    html = '<html><head><meta name="description" content="Official site."></head><body>NO 923609016 MVA</body></html>'
    with respx.mock() as respx_mock:
        respx_mock.get("https://www.verified.com").respond(status_code=200, text=html, headers={"content-type": "text/html"})
        facts, status = await enrich_from_website_with_status("https://www.verified.com", orgnr, legal_name)
    assert status == "available"
    facts_map = {f.field_name: f for f in facts}
    assert "website" in facts_map
    assert facts_map["website"].value == "verified.com"
    assert facts_map["website"].content_hash is not None
    assert len(facts_map["website"].content_hash) == 64
    assert facts_map["website"].extraction_method == "http_verification"
    assert "website_description" in facts_map
    assert facts_map["website_description"].value == "Official site."
    assert facts_map["website_description"].extraction_method == "html_meta"


@pytest.mark.asyncio
async def test_enrich_from_website_follows_verified_company_careers_and_news_links() -> None:
    from signalpost.extractors.website_enrichment import enrich_from_website_with_status

    website = "https://www.example.no"
    orgnr = "923609016"
    legal_name = "EXAMPLE AS"
    homepage = """
    <html>
      <body>
        <p>EXAMPLE AS, org.nr. 923609016</p>
        <a href="/karriere">Karriere</a>
        <a href="/nyheter">Nyheter</a>
      </body>
    </html>
    """
    careers = """
    <html>
      <body>
        <h1>EXAMPLE AS Karriere</h1>
        <p>Org.nr. 923609016</p>
        <a href="/stillinger/utvikler">Utvikler</a>
        <p>1 ledige stillinger</p>
      </body>
    </html>
    """
    news = """
    <html>
      <body>
        <h1>EXAMPLE AS Nyheter</h1>
        <p>Org.nr. 923609016</p>
        <article class="news">
          <h2>EXAMPLE AS åpner nytt kontor</h2>
          <time datetime="2026-10-01">1.10.2026</time>
        </article>
      </body>
    </html>
    """

    with respx.mock(assert_all_called=False) as respx_mock:
        respx_mock.get(f"{website}/karriere").respond(
            status_code=200,
            text=careers,
            headers={"content-type": "text/html"},
        )
        respx_mock.get(f"{website}/nyheter").respond(
            status_code=200,
            text=news,
            headers={"content-type": "text/html"},
        )
        respx_mock.get(website).respond(
            status_code=200,
            text=homepage,
            headers={"content-type": "text/html"},
        )

        facts, status = await enrich_from_website_with_status(
            website,
            orgnr,
            legal_name,
        )

    assert status == "available"
    assert any(f.field_name == "job_openings_count" and f.value == 1 for f in facts)
    assert any(f.field_name == "latest_news_title" for f in facts)
    assert any(f.source_url.endswith("/karriere") for f in facts if f.field_name == "job_openings_count")
    assert any(f.source_url.endswith("/nyheter") for f in facts if f.field_name == "latest_news_title")


@pytest.mark.asyncio
async def test_enrich_from_website_restricted_domain_policy() -> None:
    """Restricted policy domains (e.g. facebook.com, linkedin.com) are blocked immediately."""
    from signalpost.extractors.website_enrichment import enrich_from_website_with_status

    orgnr = "923609016"
    legal_name = "EQUINOR ASA"

    # Social media / restricted domain should be blocked with 0 requests
    facts, status = await enrich_from_website_with_status("https://www.facebook.com/equinor", orgnr, legal_name)
    assert len(facts) == 0
    assert status == "blocked"

    facts, status = await enrich_from_website_with_status("https://linkedin.com/company/equinor", orgnr, legal_name)
    assert len(facts) == 0
    assert status == "blocked"


@pytest.mark.asyncio
async def test_enrich_from_website_implausible_url_skipped() -> None:
    """Garbage / placeholder strings are recognized as missing with 0 HTTP calls."""
    from signalpost.extractors.website_enrichment import enrich_from_website_with_status

    orgnr = "923609016"
    legal_name = "EQUINOR ASA"

    for bad_url in ["-", "ingen", "ikke oppgitt", "http://", "none", ""]:
        facts, status = await enrich_from_website_with_status(bad_url, orgnr, legal_name)
        assert len(facts) == 0
        assert status == "missing"


def test_is_identity_verified_edge_cases() -> None:
    """Edge cases for identity verification on web pages."""
    orgnr = "923609016"
    legal_name = "EQUINOR ASA"

    # 1. Hyphenated org number
    assert is_identity_verified_on_page("Org: 923-609-016", orgnr, legal_name) is True

    # 2. Dotted org number
    assert is_identity_verified_on_page("Foretaksnr: 923.609.016", orgnr, legal_name) is True

    # 3. HTML tags inside or surrounding number
    assert is_identity_verified_on_page("<td>923 609 016</td>", orgnr, legal_name) is True
    assert is_identity_verified_on_page("<span>923</span> <span>609</span> <span>016</span>", orgnr, legal_name) is True

    # 4. HTML entities in company name (e.g. &amp;, &oslash;)
    assert is_identity_verified_on_page(
        "Welcome to A &amp; B AS corporate site.",
        orgnr,
        "A & B AS",
    ) is True

    # 5. Parked / for sale domain rejected
    parked_html = "<html><body><h1>This domain is for sale!</h1><p>Org: 923609016</p></body></html>"
    assert is_identity_verified_on_page(parked_html, orgnr, legal_name) is False

    sedo_html = "<html><body>Sedoparking - Buy this domain</body></html>"
    assert is_identity_verified_on_page(sedo_html, orgnr, legal_name) is False


def test_extract_page_title_and_meta_description_resilience() -> None:
    """Title and meta description extractors handle attributes, unescaping, and alternate formats."""
    from signalpost.extractors.website_enrichment import extract_meta_description, extract_page_title

    # Title with attributes & HTML entity
    html_title = '<title lang="no" class="site-title">Equinor &amp; Partners</title>'
    assert extract_page_title(html_title) == "Equinor & Partners"

    # Meta description with content before name
    html_meta_1 = '<meta content="Leading energy company &amp; supplier." name="description">'
    assert extract_meta_description(html_meta_1) == "Leading energy company & supplier."

    # Meta description with extra attributes
    html_meta_2 = '<meta name="description" lang="en" content="Global energy leader.">'
    assert extract_meta_description(html_meta_2) == "Global energy leader."

    # og:description fallback
    html_meta_3 = '<meta property="og:description" content="Official Equinor open graph profile.">'
    assert extract_meta_description(html_meta_3) == "Official Equinor open graph profile."


def test_identity_matching_rejects_related_company_with_shared_name() -> None:
    html = """
    <html>
      <head><title>Roger Aamodt Eiendom</title></head>
      <body>Roger Aamodt Eiendom AS</body>
    </html>
    """
    assert is_identity_verified_on_page(
        html,
        "999999999",
        "ROGER AAMODT BYGG AS",
        domain="rogeraamodteiendom.no",
    ) is False


def test_identity_matching_rejects_parent_brand_without_registered_identity() -> None:
    html = """
    <html>
      <head><title>Otis Elevator Company</title></head>
      <body>Otis Elevator Company global website.</body>
    </html>
    """
    assert is_identity_verified_on_page(
        html,
        "999999999",
        "OTIS AS",
        domain="youtube.com",
    ) is False
