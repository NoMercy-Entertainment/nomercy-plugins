#!/usr/bin/env python3
"""Mirrors the signed marketplace index into index.json.

Current servers read the marketplace themselves and check every signature. This
file is what older servers still read, and they check nothing. So the check
happens here, before a version is published.

Four rules it will not break:

**It lists only what the marketplace signed.** Every version from a source is
verified against a key this repository pins in trusted-keys.json, or one a
pinned key endorsed. A version that does not check out is reported and left out.

**It follows the marketplace.** A signed version the marketplace stopped
listing leaves, and so does anything on the marketplace's signed revocation list.

**It keeps what predates signing.** The unsigned versions already in index.json
stay until they are revoked, so an older server keeps what it could install.
Nothing unsigned is ever added.

**It writes nothing it cannot trust.** When the keys or the revocation list
cannot be read or verified, index.json stays as it is and the run fails.

Usage:
    python tools/build-index.py            # rewrite index.json
    python tools/build-index.py --check    # fail if it would change anything
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

ROOT = Path(__file__).resolve().parent.parent
SOURCES = ROOT / "sources.json"
INDEX = ROOT / "index.json"
TRUSTED = ROOT / "trusted-keys.json"

# A plugin id is a Ulid: 26 characters of Crockford base32. It is not a GUID —
# IPlugin.Id is a Ulid, and every plugin in this catalogue uses one. The schema
# said "uuid" for a long time and described a format nothing here has ever used.
ULID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
SHA256 = re.compile(r"^[a-f0-9]{64}$")
VERSION = re.compile(r"^\d+(\.\d+){1,3}$")
# A revocation may name a lone major ("2"), which the server reads as 2.0.
REVOKED_VERSION = re.compile(r"^\d+(\.\d+){0,3}$")
VERSION_PARTS = 4
TIERS = ("free", "paid")
# build-index does not validate the optional marketplace fields beyond tier; tools/validate-index.mjs
# checks the whole index against schema.json.
MARKETPLACE_FIELDS = ("publisherName", "price", "homepage", "supportUrl", "screenshots", "categories", "license")
# The media server signs and checks the same text (PluginMarketplaceKeys.EndorsementTag).
ENDORSEMENT_TAG = "nomercy-marketplace-key-v1"
USER_AGENT = "nomercy-plugins-catalogue"
UNREADABLE = (urllib.error.URLError, ValueError, TimeoutError)


def order(version: str) -> tuple[int, ...]:
    """Newest first, compared as numbers so 1.10.0 outranks 1.9.0."""
    return tuple(int(part) for part in version.split("."))


def same_version(revoked: str, listed: str) -> bool:
    """1, 1.2 and 1.2.0.0 are one version; a pre-release or build label is not compared."""
    numbers = re.split(r"[-+]", revoked)[0].strip()
    if not REVOKED_VERSION.match(numbers) or not REVOKED_VERSION.match(listed):
        return False

    def padded(version: str) -> tuple[int, ...]:
        return (order(version) + (0,) * VERSION_PARTS)[:VERSION_PARTS]

    return padded(numbers) == padded(listed)


def fetch_text(url: str) -> str:
    # The marketplace's edge answers 403 to a client that does not name itself.
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as answer:
        return answer.read().decode("utf-8")


def complain(where: str, message: str) -> None:
    print(f"  {where}: {message}", file=sys.stderr)


def verifies(public_key: str, signature: str, content: bytes) -> bool:
    """Whether this base64 ed25519 signature over the content was made by this base64 public key."""
    try:
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True))
        key.verify(base64.b64decode(signature, validate=True), content)
    except (InvalidSignature, ValueError, binascii.Error):
        return False
    return True


def signed_subject(plugin: dict, version: dict) -> bytes:
    """The exact bytes the marketplace signs for a version (nomercy-tv PluginSigner::subjectFor)."""
    subject = {
        "capabilities": version.get("capabilities", []),
        "id": plugin.get("id"),
        "publisher": plugin.get("publisherId"),
        "sha256": version.get("checksum"),
        "tier": plugin.get("tier"),
        "version": version.get("version"),
    }
    return json.dumps(subject, sort_keys=True, separators=(",", ":")).encode("utf-8")


def endorsed_content(key: dict) -> bytes:
    """The exact bytes a trusted key signs to vouch for a new one."""
    return f"{ENDORSEMENT_TAG}\n{key.get('kid')}\nEd25519\n{key.get('public_key')}".encode("utf-8")


def trusted_keys(pinned: list[dict], published: list[dict]) -> dict[str, str]:
    """Pinned keys, plus published keys a trusted key endorsed, without any the marketplace revoked."""
    revoked = {key.get("kid") for key in published if key.get("revoked")}
    trusted = {key["kid"]: key["public_key"] for key in pinned if key["kid"] not in revoked}

    grew = True
    while grew:
        grew = False
        for key in published:
            kid = key.get("kid")
            endorser = trusted.get(key.get("endorsed_by") or "")
            if not kid or kid in trusted or kid in revoked or not endorser:
                continue
            if verifies(endorser, key.get("endorsement") or "", endorsed_content(key)):
                trusted[kid] = key["public_key"]
                grew = True

    return trusted


def revoked_entries(document: str, keys: dict[str, str]) -> list[dict]:
    """The entries of the marketplace's revocation list; a ValueError when its signature fails.

    The signature covers the issue time and the entries exactly as they were sent
    (PluginSignedEnvelope.Verifies), so the entries are cut from the text, not encoded again.
    """
    parsed = json.loads(document)
    signature = parsed.get("signature") or {}
    marker = '"entries":'
    start = document.find(marker) + len(marker)
    _, end = json.JSONDecoder().raw_decode(document, start)
    content = (str(parsed.get("issued_at")) + document[start:end]).encode("utf-8")
    public_key = keys.get(signature.get("kid") or "")

    if not public_key or not verifies(public_key, signature.get("value") or "", content):
        raise ValueError("the revocation list is not signed by a key this catalogue trusts")

    return parsed["entries"]


def revokes(entry: dict, identity: str, version: dict) -> bool:
    """The media server's match rule: package hash when both sides have one, else version."""
    if entry.get("listing_id") != identity:
        return False

    package, number = entry.get("sha256"), entry.get("version")
    if package is None and number is None:
        return True
    if package is not None and version.get("checksum"):
        return package.lower() == version["checksum"].lower()

    return number is not None and same_version(number, version.get("version", ""))


def withdraw(index: dict, entries: list[dict]) -> None:
    """Remove every revoked version, and a plugin that has no version left."""
    for plugin in index["plugins"]:
        plugin["versions"] = [
            version for version in plugin["versions"]
            if not any(revokes(entry, plugin["id"], version) for entry in entries)
        ]

    index["plugins"] = [plugin for plugin in index["plugins"] if plugin["versions"]]


def check_signing(plugin: dict, version: dict, where: str, keys: dict[str, str], problems: list[str]) -> bool:
    """A version is fit only when a trusted marketplace key signed exactly what is listed."""
    number = version.get("version", "")

    if not version.get("signature"):
        problems.append(f"{where}: {number} has no signature, and this catalogue lists only signed versions")
        return False

    covered = {
        "kid": version.get("kid"),
        "checksum": version.get("checksum"),
        "publisherId": plugin.get("publisherId"),
        "tier": plugin.get("tier"),
    }
    missing = [field for field, value in covered.items() if not value]
    for field in missing:
        problems.append(f"{where}: {number} is signed but has no {field}, which the signature covers")

    capabilities = version.get("capabilities", [])
    listed_properly = isinstance(capabilities, list) and all(isinstance(item, str) for item in capabilities)
    if not listed_properly:
        problems.append(f"{where}: {number} has capabilities that are not a list of strings")

    if missing or not listed_properly:
        return False

    public_key = keys.get(version["kid"])
    if not public_key:
        problems.append(f"{where}: {number} is signed by {version['kid']}, a key this catalogue does not trust")
        return False

    if not verifies(public_key, version["signature"], signed_subject(plugin, version)):
        problems.append(f"{where}: {number} has a signature that does not check out against what is listed")
        return False

    return True


def check_listing(plugin: dict, where: str, problems: list[str]) -> bool:
    """Whether the plugin entry itself is fit to publish, apart from its versions."""
    ok = True

    for field in ("id", "name", "description", "versions"):
        if not plugin.get(field):
            problems.append(f"{where}: a plugin has no {field}")
            ok = False

    # The server reads tier as its PluginTier enum (free, paid); anything else fails the whole refresh.
    if "tier" in plugin and plugin["tier"] not in TIERS:
        problems.append(f"{where}: tier '{plugin['tier']}' is not one of free, paid")
        ok = False

    identity = plugin.get("id", "")
    if identity and not ULID.match(identity):
        problems.append(f"{where}: '{identity}' is not a Ulid (26 of 0-9 A-Z, no I L O U)")
        ok = False

    return ok


def check_version(plugin: dict, version: dict, where: str, keys: dict[str, str], problems: list[str]) -> bool:
    """Whether one version is fit to publish, saying why when it is not."""
    ok = True
    number = version.get("version", "")

    if not VERSION.match(number):
        problems.append(f"{where}: version '{number}' is not dotted numeric")
        ok = False

    if not version.get("downloadUrl", "").startswith("https://"):
        problems.append(f"{where}: {number} downloads over something other than https")
        ok = False

    checksum = version.get("checksum")
    if checksum and not SHA256.match(checksum):
        problems.append(f"{where}: {number} has a checksum that is not lowercase sha-256 hex")
        ok = False

    return check_signing(plugin, version, where, keys, problems) and ok


def check_plugin(plugin: dict, where: str, problems: list[str], keys: dict[str, str]) -> bool:
    """Whether the plugin and every version of it are fit to publish."""
    listing = check_listing(plugin, where, problems)
    versions = [check_version(plugin, version, where, keys, problems) for version in plugin.get("versions", [])]
    return listing and all(versions)


def merge(index: dict, plugin: dict) -> None:
    """Add or update one plugin: its signed versions become the source's, its unsigned ones stay."""
    for existing in index["plugins"]:
        if existing["id"] != plugin["id"]:
            continue

        # What the plugin says about itself is its own to change.
        for field in ("name", "description", "author", "projectUrl", "publisherId", "tier", *MARKETPLACE_FIELDS):
            if plugin.get(field):
                existing[field] = plugin[field]

        incoming = {version["version"] for version in plugin["versions"]}
        kept = [
            version for version in existing["versions"]
            if not version.get("signature") and version["version"] not in incoming
        ]
        existing["versions"] = sorted(
            kept + plugin["versions"], key=lambda version: order(version["version"]), reverse=True
        )
        return

    index["plugins"].append(plugin)


def read_trust(settings: dict) -> tuple[dict[str, str], list[dict]]:
    """The keys to trust and what is revoked; raises when either cannot be read or verified."""
    pinned = json.loads(TRUSTED.read_text(encoding="utf-8"))["keys"]
    keys = trusted_keys(pinned, json.loads(fetch_text(settings["keys"])).get("keys", []))
    return keys, revoked_entries(fetch_text(settings["revocations"]), keys)


def gather(settings: dict, index: dict, keys: dict[str, str], problems: list[str]) -> None:
    """Bring every source's verified versions into the index."""
    seen: dict[str, str] = {}
    every_source_read = True

    for source in settings["sources"]:
        name, url = source.get("name", "?"), source["url"]
        print(f"{name}: {url}")

        try:
            document = json.loads(fetch_text(url))
        except UNREADABLE as unreachable:
            complain(name, f"could not be read ({unreachable}); leaving its plugins as they are")
            problems.append(f"{name}: {unreachable}")
            every_source_read = False
            continue

        for plugin in document.get("plugins", []):
            if not check_listing(plugin, name, problems):
                continue

            identity = plugin["id"]
            if identity in seen and seen[identity] != name:
                problems.append(f"{name}: id {identity} is already claimed by {seen[identity]}")
                continue

            seen[identity] = name
            fit = [version for version in plugin["versions"] if check_version(plugin, version, name, keys, problems)]
            merge(index, {**plugin, "versions": fit})
            print(f"  {plugin['name']}: {[version['version'] for version in fit]}")

    # A plugin no source offers any more keeps only what predates signing.
    if every_source_read:
        for plugin in index["plugins"]:
            if plugin["id"] not in seen:
                plugin["versions"] = [version for version in plugin["versions"] if not version.get("signature")]


def main() -> int:
    checking = "--check" in sys.argv

    settings = json.loads(SOURCES.read_text(encoding="utf-8"))
    index = json.loads(INDEX.read_text(encoding="utf-8"))
    before = json.dumps(index, sort_keys=True)

    try:
        keys, revoked = read_trust(settings)
    except UNREADABLE as untrusted:
        print(f"the keys or the revocation list cannot be trusted ({untrusted}); index.json stays as it is",
              file=sys.stderr)
        return 1

    problems: list[str] = []
    gather(settings, index, keys, problems)
    withdraw(index, revoked)

    index["plugins"].sort(key=lambda plugin: plugin["name"].lower())
    after = json.dumps(index, sort_keys=True)

    if problems:
        print("\nproblems:", file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)

    if before == after:
        print("\nindex.json is already what the sources say")
        return 1 if problems else 0

    if checking:
        print("\nindex.json is not what the sources say", file=sys.stderr)
        return 1

    INDEX.write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")
    print("\nindex.json rewritten")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
