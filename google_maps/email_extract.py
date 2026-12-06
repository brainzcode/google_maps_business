"""Pure, deterministic email extraction from raw HTML.

This module never touches the network. Every function here is a pure
transformation of text/HTML into emails, which is exactly what makes the
*accuracy* of the enrichment feature testable and guaranteeable: given a page,
we extract precisely the addresses a human would, decode the common
obfuscations, and — just as importantly — never emit a garbage address.

The two guarantees this module is built and tested to keep:

  1. If a real, contactable email is present in the HTML (plain, in a
     ``mailto:``, HTML-entity encoded, bracket-obfuscated, or Cloudflare
     ``data-cfemail`` encoded), it is found.
  2. Machine noise — tracking pixels like ``logo@2x.png``, template
     placeholders like ``you@example.com``, ``noreply@…`` senders, and asset
     filenames that merely look like emails — is never returned.

Recall-vs-precision stance: where an obfuscation is ambiguous (bare
``name at domain dot com`` prose), we deliberately do **not** guess, because a
single false positive is worse than a miss for lead generation.
"""

from __future__ import annotations

import html
import re
from urllib.parse import urljoin, urlsplit, unquote

# ── The email pattern ────────────────────────────────────────────────────────
# Local part and domain kept deliberately conservative. The negative lookbehind
# stops us gluing onto a preceding word/number (e.g. the "2x" in "logo@2x.png"
# still parses, but is dropped later by the asset-extension filter). The TLD is
# validated separately so we can reject file extensions that a bare ``[a-z]{2,}``
# would happily accept.
_EMAIL_CORE = r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?)+"
EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+\-@.])" + _EMAIL_CORE)

# Local parts that are never a usable contact address.
_NOISE_LOCALPARTS = frozenset({
    "noreply", "no-reply", "donotreply", "do-not-reply", "no.reply",
    "postmaster", "mailer-daemon", "mailerdaemon", "bounce", "bounces",
    "root", "cron", "daemon",
})

# Domains that only ever appear as boilerplate, tracking, or CMS/host internals
# — never as a business's real inbox. Matched against the registrable domain and
# as a suffix (so ``foo.sentry.wixpress.com`` is caught too).
_NOISE_DOMAINS = frozenset({
    "example.com", "example.org", "example.net", "domain.com", "email.com",
    "yourdomain.com", "yourcompany.com", "company.com", "mydomain.com",
    "sentry.io", "sentry.wixpress.com", "wixpress.com", "wix.com",
    "squarespace.com", "godaddy.com", "wordpress.com", "wp.com", "w.org",
    "schema.org", "w3.org", "googleapis.com", "gstatic.com", "cloudflare.com",
    "shopify.com", "myshopify.com", "webflow.com", "weebly.com", "durable.co",
})

# Last-label tokens that mean "this was a filename, not an email".
_ASSET_EXTS = frozenset({
    "png", "jpg", "jpeg", "gif", "webp", "svg", "bmp", "ico", "tif", "tiff",
    "css", "js", "mjs", "json", "xml", "woff", "woff2", "ttf", "eot", "otf",
    "mp4", "webm", "mp3", "wav", "pdf", "zip", "gz", "map",
})

# Multi-label public suffixes we care about, so ``co.uk`` etc. resolve to a
# sensible registrable domain without pulling in a full public-suffix list.
_MULTI_SUFFIXES = frozenset({
    "co.uk", "org.uk", "me.uk", "ltd.uk", "plc.uk", "net.uk", "sch.uk", "ac.uk",
    "gov.uk", "com.au", "net.au", "org.au", "co.nz", "org.nz", "net.nz",
    "co.za", "com.br", "com.mx", "co.in", "co.jp", "com.sg", "com.hk",
})

# Role prefixes worth surfacing first, best → worst. A domain-matching address
# always outranks these; this only orders the remainder.
_ROLE_PRIORITY = (
    "info", "contact", "contactus", "hello", "enquiries", "enquiry",
    "inquiries", "inquiry", "office", "reception", "mail", "email",
    "sales", "admin", "team", "support", "help",
)

# Characters that commonly wrap or abut an inline address; stripped from both
# ends of a candidate in a single pass so ordering (e.g. "<a@b.com>.") is moot.
_WRAP_CHARS = " \t\r\n\f\v\"'<>()[]{}.,;:!?|"

# Anchor/path keywords that mark a link as likely to carry contact details.
_CONTACT_KEYWORDS = (
    "contact", "kontakt", "contacto", "contatti", "about", "about-us",
    "aboutus", "team", "staff", "people", "impressum", "support", "connect",
    "reach", "get-in-touch", "getintouch", "enquir", "inquir",
)


# ── De-obfuscation ───────────────────────────────────────────────────────────

def decode_cfemail(hexstr: str) -> str:
    """Decode a Cloudflare ``data-cfemail`` / ``#…`` hex token to an email.

    Cloudflare XORs each byte of the address against the first byte (the key).
    Returns ``""`` for malformed input.

    >>> decode_cfemail("7c15121a133c19041d110c1019521f1311")
    'info@example.com'
    """
    if not hexstr or len(hexstr) < 4 or len(hexstr) % 2 != 0:
        return ""
    try:
        data = bytes.fromhex(hexstr)
    except ValueError:
        return ""
    key = data[0]
    try:
        return "".join(chr(b ^ key) for b in data[1:])
    except ValueError:  # pragma: no cover - chr always valid for a byte xor byte
        return ""


_CFEMAIL_ATTR_RE = re.compile(r'data-cfemail\s*=\s*["\']([0-9a-fA-F]+)["\']')
_CFEMAIL_HREF_RE = re.compile(r'/cdn-cgi/l/email-protection#([0-9a-fA-F]+)')

# Bracketed / parenthesised obfuscation only — deliberately not bare "at"/"dot"
# prose, which produces false positives. Order matters: normalise " at " forms
# to "@" and " dot " forms to "." when clearly delimited by brackets.
_AT_RE = re.compile(r"\s*[\(\[\{]\s*(?:at|@)\s*[\)\]\}]\s*", re.IGNORECASE)
_DOT_RE = re.compile(r"\s*[\(\[\{]\s*(?:dot|\.)\s*[\)\]\}]\s*", re.IGNORECASE)


def deobfuscate(text: str) -> str:
    """Collapse bracketed ``[at]`` / ``(dot)`` obfuscation into ``@`` and ``.``.

    Conservative by design — only clearly delimited tokens are rewritten.

    >>> deobfuscate("info [at] acme [dot] com")
    'info@acme.com'
    >>> deobfuscate("look at this and sort it out")
    'look at this and sort it out'
    """
    text = _AT_RE.sub("@", text)
    text = _DOT_RE.sub(".", text)
    return text


# ── Normalisation & validation ───────────────────────────────────────────────

def normalize_email(raw: str) -> str:
    """Lower-case and strip wrapping punctuation from a candidate address.

    Returns ``""`` if the result is not a syntactically valid email.
    """
    if not raw:
        return ""
    # One pass strips every wrapping/abutting char from both ends, so the order
    # they appear in ("<a@b.com>." vs ".(a@b.com)") never matters.
    e = raw.strip(_WRAP_CHARS).lower()
    if e.count("@") != 1:
        return ""
    local, _, domain = e.partition("@")
    if not local or not domain or "." not in domain:
        return ""
    if len(local) > 64 or len(domain) > 255:
        return ""
    labels = domain.split(".")
    if any(not lbl for lbl in labels):  # empty label => "a@b..com" or trailing dot
        return ""
    tld = labels[-1]
    if len(tld) < 2 or not tld.isalpha():
        return ""
    # Re-validate the whole thing against the core pattern so odd characters
    # that slipped through (spaces mid-string, etc.) are rejected.
    if not re.fullmatch(_EMAIL_CORE, e):
        return ""
    return e


def is_noise_email(email: str) -> bool:
    """True if ``email`` is machine noise, a placeholder, or an asset filename.

    Assumes a already-normalised address. Errs toward rejecting: for lead-gen a
    false positive is costlier than a miss.
    """
    if not email or email.count("@") != 1:
        return True
    local, _, domain = email.partition("@")
    labels = domain.split(".")
    tld = labels[-1]
    if tld in _ASSET_EXTS:
        return True
    if local in _NOISE_LOCALPARTS:
        return True
    # Retina/image sprite refs: "icon@2x.png" already caught by ext, but also
    # bare "@2x" style locals with a numeric-x domain head.
    if re.fullmatch(r"\d+x", labels[0]):
        return True
    reg = registrable_domain(domain)
    if domain in _NOISE_DOMAINS or reg in _NOISE_DOMAINS:
        return True
    if any(domain == d or domain.endswith("." + d) for d in _NOISE_DOMAINS):
        return True
    return False


# ── Hosts & domains ──────────────────────────────────────────────────────────

def site_host(url: str) -> str:
    """The lower-cased hostname of ``url`` with a leading ``www.`` removed."""
    if not url:
        return ""
    candidate = url if "//" in url else "//" + url
    host = (urlsplit(candidate).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def registrable_domain(host_or_url: str) -> str:
    """Best-effort registrable domain (``sub.acme.co.uk`` → ``acme.co.uk``).

    Uses a small multi-label public-suffix set; everything else collapses to the
    final two labels. Good enough for same-site matching and per-domain dedup.
    """
    host = site_host(host_or_url) if ("/" in host_or_url or "@" in host_or_url) else host_or_url.lower()
    host = host[4:] if host.startswith("www.") else host
    labels = [l for l in host.split(".") if l]
    if len(labels) <= 2:
        return ".".join(labels)
    last2 = ".".join(labels[-2:])
    if last2 in _MULTI_SUFFIXES:
        return ".".join(labels[-3:])
    return last2


def _domain_matches_site(email_domain: str, site_reg: str) -> bool:
    if not site_reg:
        return False
    ereg = registrable_domain(email_domain)
    return ereg == site_reg


# ── Extraction ───────────────────────────────────────────────────────────────

def _role_rank(local: str) -> int:
    for i, role in enumerate(_ROLE_PRIORITY):
        if local == role or local.startswith(role):
            return i
    return len(_ROLE_PRIORITY)


def rank_emails(emails, site_url: str = "") -> list[str]:
    """Deduplicate and order candidates best contact first, deterministically.

    Priority: address on the site's own domain → role inbox (info@, contact@…)
    → everything else. Ties break alphabetically so output is stable for tests.
    """
    site_reg = registrable_domain(site_url) if site_url else ""
    unique: list[str] = []
    seen = set()
    for e in emails:
        if e and e not in seen:
            seen.add(e)
            unique.append(e)

    def key(e: str):
        local, _, domain = e.partition("@")
        on_site = 0 if _domain_matches_site(domain, site_reg) else 1
        return (on_site, _role_rank(local), e)

    return sorted(unique, key=key)


def _harvest_mailto(html_text: str) -> list[str]:
    """Pull every address out of ``mailto:`` hrefs (handles %40 and lists)."""
    found: list[str] = []
    for m in re.finditer(r'mailto:([^"\'>\s]+)', html_text, re.IGNORECASE):
        raw = unquote(m.group(1))
        raw = raw.split("?", 1)[0]  # drop ?subject=… &body=…
        for part in raw.split(","):
            found.append(part)
    return found


def extract_emails(html_text: str, page_url: str = "") -> list[str]:
    """Return ranked, de-noised emails found anywhere in ``html_text``.

    Sources, in order of confidence: Cloudflare ``cfemail`` tokens, ``mailto:``
    links, then the de-obfuscated visible text. The result is normalised,
    filtered for noise, deduplicated, and ranked (see :func:`rank_emails`).
    """
    if not html_text:
        return []

    candidates: list[str] = []

    # 1) Cloudflare-obfuscated addresses (attribute and href#hex forms).
    for m in _CFEMAIL_ATTR_RE.finditer(html_text):
        candidates.append(decode_cfemail(m.group(1)))
    for m in _CFEMAIL_HREF_RE.finditer(html_text):
        candidates.append(decode_cfemail(m.group(1)))

    # 2) mailto: links (highest-confidence explicit contact).
    candidates.extend(_harvest_mailto(html_text))

    # 3) Visible text: unescape entities (&#64; → @), collapse bracketed
    #    obfuscation, then regex-scan.
    decoded = deobfuscate(html.unescape(html_text))
    candidates.extend(EMAIL_RE.findall(decoded))

    cleaned: list[str] = []
    for c in candidates:
        e = normalize_email(c)
        if e and not is_noise_email(e):
            cleaned.append(e)

    return rank_emails(cleaned, page_url)


# ── Contact-page discovery ───────────────────────────────────────────────────

def find_contact_links(html_text: str, base_url: str, cap: int = 3) -> list[str]:
    """Same-site links likely to hold contact details, best candidates first.

    Only http(s) links on the base page's registrable domain are returned, so a
    crawl can never wander off-site. Ordered by how strongly the link looks like
    a contact/about page, then deduplicated and capped.
    """
    if not html_text or not base_url:
        return []
    base_reg = registrable_domain(base_url)
    scored: list[tuple[int, str]] = []
    seen = set()

    for m in re.finditer(r'<a\b[^>]*?href\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</a>',
                         html_text, re.IGNORECASE | re.DOTALL):
        href = m.group(1).strip()
        anchor = re.sub(r"<[^>]+>", " ", m.group(2)).lower()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        absolute = urljoin(base_url, href)
        scheme = urlsplit(absolute).scheme
        if scheme not in ("http", "https"):
            continue
        if registrable_domain(absolute) != base_reg:
            continue
        normalized = absolute.split("#", 1)[0]
        if normalized in seen:
            continue
        haystack = (href + " " + anchor).lower()
        rank = next((i for i, kw in enumerate(_CONTACT_KEYWORDS) if kw in haystack), None)
        if rank is None:
            continue
        seen.add(normalized)
        scored.append((rank, normalized))

    scored.sort(key=lambda t: t[0])
    return [url for _, url in scored[:cap]]
