#!/usr/bin/env python3
"""Localize Chinese prose to Vietnamese while preserving code and technical data.

The CI localization job uses this file as a batch translator.  It deliberately
works on string/comment/prose spans instead of translating whole source files.
Set DYLIX_TRANSLATE_URL to use a compatible Google translate_a/single endpoint.
Set DYLIX_TRANSLATE_METHOD=GET for a GET-only compatible endpoint.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HAN_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af]")
JAPANESE_RE = re.compile(r"[\u3040-\u30ff]")
HANGUL_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff]")
SENTINEL_RE = re.compile(r"\{\{_\d+\}\}")
URL_RE = re.compile(r"(?:https?|file)://[^\s<>\"'`]+", re.I)
MAX_UNIT = 900
# POST form bodies avoid the URL-length limit of the unofficial endpoint.
# Larger batches stay below the endpoint's request-rate quota.
MAX_BATCH_CHARS = 12000
MAX_BATCH_UNITS = 200

C_STYLE = {
    ".c", ".h", ".cc", ".cpp", ".cxx", ".m", ".mm", ".swift", ".js",
    ".jsx", ".ts", ".tsx", ".java", ".kt", ".kts", ".cs", ".css",
}
HASH_STYLE = {".py", ".pyw", ".sh", ".bash", ".zsh", ".pl", ".pm", ".rb", ".yaml", ".yml", ".toml", ".ini", ".cfg"}
JS_STYLE = {".js", ".jsx", ".ts", ".tsx"}
PY_STYLE = {".py", ".pyw"}
MARKUP_STYLE = {".html", ".htm", ".xml", ".plist"}
PROSE_STYLE = {".md", ".markdown", ".txt", ".rst", ".pod", ".adoc"}
TEXT_FENCE_LANGS = {"", "text", "txt", "plain", "markdown", "md", "zh", "zh-cn", "vi"}

# These values can be matched, executed, hashed, or used as resource paths.
SENSITIVE_JSON_KEYS = {
    "anycontains", "allcontains", "nonecontains", "contains", "pattern", "regex",
    "match", "diagnosticconditions", "body", "prefixtemplate", "suffixtemplate",
    "systemprompt", "prompt", "instructions", "file", "sourcefile", "ipa", "path",
    "repository", "revision", "builtinkey", "url", "baseurl", "documentationurl",
    "authorizationurl", "tokenurl", "revokeurl", "scope", "handler", "category",
    "changekind", "status", "evidence",
}
LEGAL_RE = re.compile(r"(?:^|/)(?:license|licence|copying|copyright|notice|third_party_notices)(?:[./_-]|$)", re.I)

# Persona display/self-check values are part of the catalog's operational
# contract.  In particular, body hashes and source filenames must remain
# byte-for-byte stable; keep the related display values stable as well.
JSON_PRESERVED_VALUE_KEYS = {
    "Resources/Personas/Builtins.json": {"name", "summary", "selfcheckreply"},
}


@dataclass(frozen=True)
class Ref:
    path: str
    start: int
    end: int


@dataclass
class Unit:
    text: str
    strict: bool
    refs: list[Ref] = field(default_factory=list)
    translation: str | None = None


@dataclass
class Prepared:
    unit: Unit
    masked: str
    tokens: list[tuple[str, str]]


class Protector:
    """Replace technical text with numeric sentinels understood by Google."""

    def __init__(self) -> None:
        self.counter = 0

    def add(self, original: str, tokens: list[tuple[str, str]]) -> str:
        token = "{{_" + str(self.counter) + "}}"
        self.counter += 1
        tokens.append((token, original))
        return token

    def protect(self, text: str, strict: bool) -> tuple[str, list[tuple[str, str]]]:
        tokens: list[tuple[str, str]] = []
        out: list[str] = []
        i = 0
        n = len(text)
        while i < n:
            # Existing sentinel-like source text is data too, not a live token.
            m = SENTINEL_RE.match(text, i)
            if m:
                out.append(self.add(m.group(0), tokens))
                i = m.end()
                continue
            m = URL_RE.match(text, i)
            if m:
                out.append(self.add(m.group(0), tokens))
                i = m.end()
                continue
            ch = text[i]
            if ch.isspace() and (strict or ch in "\r\n"):
                j = i + 1
                while j < n and text[j].isspace() and (strict or text[j] in "\r\n"):
                    j += 1
                out.append(self.add(text[i:j], tokens))
                i = j
                continue
            if "!" <= ch <= "~":
                j = i + 1
                while j < n and "!" <= text[j] <= "~" and not SENTINEL_RE.match(text, j):
                    j += 1
                out.append(self.add(text[i:j], tokens))
                i = j
                continue
            # Keep icons, arrows, punctuation and existing non-Han letters intact.
            if ord(ch) > 127 and not is_han(ch):
                j = i + 1
                while j < n and ord(text[j]) > 127 and not is_han(text[j]) and not text[j].isspace():
                    j += 1
                out.append(self.add(text[i:j], tokens))
                i = j
                continue
            out.append(ch)
            i += 1
        return "".join(out), tokens


def is_han(ch: str) -> bool:
    cp = ord(ch)
    return 0x3400 <= cp <= 0x9FFF or 0xF900 <= cp <= 0xFAFF or 0x20000 <= cp <= 0x323AF


def is_path_like(text: str) -> bool:
    s = text.strip()
    if not s or any(c in s for c in "。！？；\n\r"):
        return False
    if re.fullmatch(r"(?:https?|file)://\S+", s, re.I):
        return True
    # A slash-containing token is a resource path, not a sentence.
    if re.fullmatch(r"\S+/\S+", s):
        return True
    return False


def sensitive_json_values(text: str, extra_keys=()) -> set[str]:
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return set()
    found: set[str] = set()
    preserved_keys = SENSITIVE_JSON_KEYS | {key.lower() for key in extra_keys}

    def walk(node, sensitive=False):
        if sensitive and isinstance(node, str):
            found.add(node)
        if isinstance(node, dict):
            for key, child in node.items():
                walk(child, sensitive or key.lower() in preserved_keys)
        elif isinstance(node, list):
            for child in node:
                walk(child, sensitive)

    walk(value)
    return found


def json_keys(value) -> set[str]:
    """Return every object key, including human-readable catalog keys."""
    found: set[str] = set()
    if isinstance(value, dict):
        for key, child in value.items():
            found.add(key)
            found.update(json_keys(child))
    elif isinstance(value, list):
        for child in value:
            found.update(json_keys(child))
    return found


def json_sensitive_snapshot(value, extra_keys=()):
    """Capture operational strings by JSON path for post-translation checks."""
    found = []
    preserved_keys = SENSITIVE_JSON_KEYS | {key.lower() for key in extra_keys}

    def walk(node, path=(), sensitive=False):
        if sensitive and isinstance(node, str):
            found.append((path, node))
        if isinstance(node, dict):
            for key, child in node.items():
                walk(child, path + (key,), sensitive or key.lower() in preserved_keys)
        elif isinstance(node, list):
            for index, child in enumerate(node):
                walk(child, path + (index,), sensitive)

    walk(value)
    return found


def chunk_ranges(text: str, limit=MAX_UNIT):
    start = 0
    while start < len(text):
        end = min(start + limit, len(text))
        if end < len(text):
            cuts = [text.rfind(mark, start, end) for mark in ("\n", "。", "！", "？", "；", ";", " ")]
            cut = max(cuts)
            if cut > start + limit // 2:
                end = cut + 1
        yield start, end
        start = end


class Catalog:
    def __init__(self) -> None:
        self.texts: dict[str, str] = {}
        self.units: dict[tuple[str, bool], Unit] = {}
        self.preserved: dict[str, list[Ref]] = defaultdict(list)
        self.preserved_spans: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self.allowed_files: set[str] = set()
        self.uncovered: list[tuple[str, int, str]] = []
        # Source strings used as lookup keys must stay in sync with JSON
        # object keys.  Collect them before extracting any source file.
        self.protected_json_keys: set[str] = set()

    def add(self, rel: str, start: int, end: int, text: str, strict=True, preserve=False):
        if not text or not HAN_RE.search(text):
            return
        if preserve or is_path_like(text) or JAPANESE_RE.search(text) or HANGUL_RE.search(text):
            self.preserved[rel].append(Ref(rel, start, end))
            return
        if len(text) > MAX_UNIT:
            for a, b in chunk_ranges(text):
                self.add(rel, start + a, start + b, text[a:b], strict, preserve)
            return
        key = (text, strict)
        unit = self.units.get(key)
        if unit is None:
            unit = Unit(text=text, strict=strict)
            self.units[key] = unit
        ref = Ref(rel, start, end)
        if ref not in unit.refs:
            unit.refs.append(ref)

    def code_units(self, rel: str, text: str, offset=0, syntax=""):
        ext = Path(rel).suffix.lower()
        syntax = syntax.lower()
        c_style = ext in C_STYLE or syntax in {"c", "cpp", "objc", "objective-c", "swift", "javascript", "typescript", "css", "java", "kotlin", "csharp"}
        basename = Path(rel).name
        hash_style = ext in HASH_STYLE or basename == "Makefile" or syntax in {"python", "py", "shell", "bash", "sh", "ruby", "perl", "yaml", "yml", "toml", "makefile"}
        json_mode = ext == ".json" and not syntax
        triple = ext in PY_STYLE or syntax in {"python", "py"}
        backtick = ext in JS_STYLE or syntax in {"javascript", "typescript", "js", "ts"}
        extra_json_keys = JSON_PRESERVED_VALUE_KEYS.get(rel, set())
        sensitive = sensitive_json_values(text, extra_json_keys) if json_mode else set()
        n = len(text)
        i = 0

        def string_at(pos: int):
            quote = text[pos]
            if triple and text.startswith(quote * 3, pos):
                delimiter = quote * 3
                j = pos + 3
                while j < n:
                    if text.startswith(delimiter, j):
                        return j + 3, pos + 3, j
                    if text[j] == "\\":
                        j += 2
                    else:
                        j += 1
                return None
            if quote == "`" and not backtick:
                return None
            j = pos + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == quote:
                    return j + 1, pos + 1, j
                if text[j] in "\r\n" and quote != "`":
                    return None
                j += 1
            return None

        while i < n:
            if c_style and text.startswith("//", i):
                j = text.find("\n", i + 2)
                if j < 0:
                    j = n
                self.add(rel, offset + i + 2, offset + j, text[i + 2:j], True)
                i = j
                continue
            if c_style and text.startswith("/*", i):
                j = text.find("*/", i + 2)
                j = n if j < 0 else j + 2
                body_end = j - 2 if j >= i + 4 and text[j - 2:j] == "*/" else j
                self.add(rel, offset + i + 2, offset + body_end, text[i + 2:body_end], True)
                i = j
                continue
            if text[i] in "\"'`":
                parsed = string_at(i)
                if parsed:
                    end, body_start, body_end = parsed
                    body = text[body_start:body_end]
                    comparable = body
                    if json_mode:
                        try:
                            comparable = json.loads('"' + body + '"')
                        except (ValueError, TypeError):
                            comparable = body
                    is_json_key = bool(json_mode and re.match(r"\s*:", text[end:]))
                    if (is_json_key or comparable in self.protected_json_keys
                            or comparable in sensitive or is_path_like(comparable)):
                        self.add(rel, offset + body_start, offset + body_end, body, True, True)
                    else:
                        self.add(rel, offset + body_start, offset + body_end, body, True)
                    i = end
                    continue
            if hash_style and text[i] == "#":
                line_start = text.rfind("\n", 0, i) + 1
                prefix = text[line_start:i]
                if not prefix.strip() or (i > 0 and text[i - 1] in " \t;"):
                    j = text.find("\n", i + 1)
                    if j < 0:
                        j = n
                    self.add(rel, offset + i + 1, offset + j, text[i + 1:j], True)
                    i = j
                    continue
            if c_style and text[i] == "#":
                m = re.match(r"#[ \t]*pragma[ \t]+mark(?:[ \t]*-[ \t]*|[ \t]+)", text[i:])
                if m:
                    body_start = i + m.end()
                    j = text.find("\n", body_start)
                    if j < 0:
                        j = n
                    self.add(rel, offset + body_start, offset + j, text[body_start:j], True)
                    i = j
                    continue
                m = re.match(r"#[ \t]*error[ \t]+", text[i:])
                if m:
                    body_start = i + m.end()
                    j = text.find("\n", body_start)
                    if j < 0:
                        j = n
                    self.add(rel, offset + body_start, offset + j, text[body_start:j], True)
                    i = j
                    continue
            if basename == "Makefile" and text[i] not in "\r\n":
                line_start = text.rfind("\n", 0, i) + 1
                if i == line_start:
                    line_end = text.find("\n", i)
                    if line_end < 0:
                        line_end = n
                    line = text[i:line_end]
                    if "=" in line and HAN_RE.search(line.split("=", 1)[1]):
                        value_start = i + line.index("=") + 1
                        self.add(rel, offset + value_start, offset + line_end, line.split("=", 1)[1], True)
                    field = re.match(r"\s*(Description|Author):[ \t]*", line)
                    if field and HAN_RE.search(line[field.end():]):
                        value_start = i + field.end()
                        self.add(rel, offset + value_start, offset + line_end, line[field.end():], True)
                    i = line_end
                    continue
            if basename == "control" and text[i] not in "\r\n":
                line_start = text.rfind("\n", 0, i) + 1
                if i == line_start:
                    line_end = text.find("\n", i)
                    if line_end < 0:
                        line_end = n
                    line = text[i:line_end]
                    m = re.match(r"(Description|Author):[ \t]*", line)
                    if m and HAN_RE.search(line[m.end():]):
                        value_start = i + m.end()
                        self.add(rel, offset + value_start, offset + line_end, line[m.end():], True)
                    i = line_end
                    continue
            i += 1

    def markup_units(self, rel: str, text: str):
        ext = Path(rel).suffix.lower()
        token_re = re.compile(r"<!--.*?-->|<script\b.*?</script\s*>|<style\b.*?</style\s*>|<[^>]*>|[^<]+", re.I | re.S)
        strict = ext != ".html" and ext != ".htm"
        for match in token_re.finditer(text):
            token = match.group(0)
            start = match.start()
            if token.startswith("<!--"):
                end = token.find("-->", 4)
                end = len(token) if end < 0 else end
                self.add(rel, start + 4, start + end, token[4:end], True)
            elif token.lower().startswith(("<script", "<style")):
                self.code_units(rel, token, start, "javascript" if token.lower().startswith("<script") else "css")
            elif token.startswith("<"):
                # Attribute values are strings; tags themselves remain untouched.
                for attr in re.finditer(r"([A-Za-z_:][-\w:.]*)\s*=\s*([\"'])(.*?)\2", token, re.S):
                    body = attr.group(3)
                    a = start + attr.start(3)
                    self.add(rel, a, a + len(body), body, True, is_path_like(body))
            else:
                self.add(rel, start, start + len(token), token, strict)

    def prose_line(self, rel: str, text: str, offset: int):
        # Inline code and HTML tags are technical content, not prose.
        protected = list(re.finditer(r"`[^`]*`|<[^>]*>", text))
        cursor = 0
        for match in protected:
            if match.start() > cursor:
                self.add(rel, offset + cursor, offset + match.start(), text[cursor:match.start()], False)
            if HAN_RE.search(match.group(0)):
                self.preserved[rel].append(Ref(rel, offset + match.start(), offset + match.end()))
            cursor = match.end()
        if cursor < len(text):
            self.add(rel, offset + cursor, offset + len(text), text[cursor:], False)

    def prose_units(self, rel: str, text: str):
        fence = None
        offset = 0
        for line in text.splitlines(keepends=True):
            content = line.rstrip("\r\n")
            ending = line[len(content):]
            marker = re.match(r"^\s*(`{3,}|~{3,})\s*([^\s`]*)", content)
            if fence is not None:
                if marker and marker.group(1)[0] == fence[0]:
                    fence = None
                elif fence[1] in TEXT_FENCE_LANGS:
                    self.prose_line(rel, content, offset)
                else:
                    # Do not rewrite executable examples or patch-like code.
                    self.preserved_spans[rel].append((offset, offset + len(line)))
            elif marker:
                fence = (marker.group(1)[0], marker.group(2).lower())
                if HAN_RE.search(content):
                    self.preserved[rel].append(Ref(rel, offset, offset + len(content)))
            else:
                self.prose_line(rel, content, offset)
            offset += len(line)

    def extract_file(self, rel: str, text: str):
        ext = Path(rel).suffix.lower()
        if ext in MARKUP_STYLE:
            self.markup_units(rel, text)
        elif ext in PROSE_STYLE:
            self.prose_units(rel, text)
        else:
            self.code_units(rel, text)

    def load(self):
        listed = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode("utf-8", "surrogateescape")
        listed_paths = list(filter(None, listed.split("\0")))
        for rel in listed_paths:
            if not rel.endswith(".json"):
                continue
            try:
                value = json.loads((ROOT / rel).read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            self.protected_json_keys.update(json_keys(value))
        for rel in listed_paths:
            if rel == "scripts/localize_vi.py" or rel.startswith(".github/"):
                continue
            if (LEGAL_RE.search(rel) or rel.endswith((".patch", ".diff"))
                    or rel.endswith("README_JP.md") or rel in {
                        "Resources/Perl/ok.pm", "Resources/Perl/Test/use/ok.pm",
                        # This assertion protects the stable persona display values.
                        "scripts/test_persona_catalog.py",
                    }):
                self.allowed_files.add(rel)
                continue
            path = ROOT / rel
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if b"\0" in data:
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if not HAN_RE.search(text):
                continue
            self.texts[rel] = text
            self.extract_file(rel, text)
        self.find_uncovered()

    def find_uncovered(self):
        self.uncovered = []
        for rel, text in self.texts.items():
            if rel in self.allowed_files:
                continue
            intervals = [(r.start, r.end) for r in self.preserved.get(rel, [])]
            intervals += self.preserved_spans.get(rel, [])
            for unit in self.units.values():
                intervals.extend((r.start, r.end) for r in unit.refs if r.path == rel)
            intervals.sort()
            for match in HAN_RE.finditer(text):
                if not any(a <= match.start() and match.end() <= b for a, b in intervals):
                    sample = text[max(0, match.start() - 35):match.end() + 35].replace("\n", "\\n")
                    self.uncovered.append((rel, match.start(), sample))

    def validate_updated(self, updated: dict[str, str]):
        """Check structural invariants before any translated file is written."""
        for rel, text in updated.items():
            if rel.endswith(".json"):
                try:
                    before = json.loads(self.texts[rel])
                    after = json.loads(text)
                except (ValueError, TypeError) as error:
                    raise RuntimeError(f"invalid JSON after localization in {rel}: {error}") from error
                if json_keys(before) != json_keys(after):
                    raise RuntimeError(f"JSON keys changed during localization in {rel}")
                extra = JSON_PRESERVED_VALUE_KEYS.get(rel, set())
                if json_sensitive_snapshot(before, extra) != json_sensitive_snapshot(after, extra):
                    raise RuntimeError(f"protected JSON values changed during localization in {rel}")
            if rel.endswith(".py") and rel != "Vendor/iSH/tests/e2e/hello/test_python2.py":
                try:
                    ast.parse(text, filename=rel)
                except SyntaxError as error:
                    raise RuntimeError(f"invalid Python after localization in {rel}: {error}") from error

    def apply(self, translations: dict[tuple[str, bool], str]):
        by_path: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
        for key, unit in self.units.items():
            translated = translations.get(key)
            if translated is None or translated == unit.text:
                continue
            for ref in unit.refs:
                by_path[ref.path].append((ref.start, ref.end, translated))
        updated: dict[str, str] = {}
        for rel, replacements in by_path.items():
            replacements.sort(key=lambda row: (row[0], row[1]))
            previous_end = -1
            protected = [(r.start, r.end) for r in self.preserved.get(rel, [])]
            protected += self.preserved_spans.get(rel, [])
            for start, end, _ in replacements:
                if start < previous_end:
                    raise RuntimeError(f"overlapping localization spans in {rel}")
                if any(start < protected_end and protected_start < end
                       for protected_start, protected_end in protected):
                    raise RuntimeError(f"localization span overlaps protected content in {rel}")
                previous_end = end
            text = self.texts[rel]
            for start, end, translated in reversed(replacements):
                text = text[:start] + translated + text[end:]
            if text != self.texts[rel]:
                updated[rel] = text
        self.validate_updated(updated)
        for rel, text in updated.items():
            (ROOT / rel).write_text(text, encoding="utf-8", newline="")
        return list(updated)


class TranslationRateLimit(RuntimeError):
    def __init__(self, retry_after=60):
        self.retry_after = retry_after
        super().__init__(f"translation rate limited; retry after {retry_after}s")


def google_translate(text: str) -> str:
    endpoint = os.environ.get(
        "DYLIX_TRANSLATE_URL",
        "https://translate.googleapis.com/translate_a/single?client=gtx&sl=zh-CN&tl=vi&dt=t",
    )
    headers = {
        "User-Agent": "Mozilla/5.0 Dylix-localization/1.0",
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    method = os.environ.get("DYLIX_TRANSLATE_METHOD", "POST").upper()
    if method == "GET":
        url = endpoint + ("&" if "?" in endpoint else "?") + urllib.parse.urlencode({"q": text})
        request = urllib.request.Request(url, headers=headers)
    elif method == "POST":
        request = urllib.request.Request(
            endpoint, data=urllib.parse.urlencode({"q": text}).encode("utf-8"),
            headers=headers, method="POST",
        )
    else:
        raise ValueError("DYLIX_TRANSLATE_METHOD must be GET or POST")
    last_error = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, list) or not payload or not isinstance(payload[0], list):
                raise ValueError("unexpected translation response")
            return "".join(part[0] for part in payload[0] if part and part[0])
        except urllib.error.HTTPError as error:
            if error.code == 429:
                try:
                    retry_after = int(error.headers.get("Retry-After", "60"))
                except ValueError:
                    retry_after = 60
                raise TranslationRateLimit(max(60, min(300, retry_after))) from error
            last_error = error
        except Exception as error:  # network and transient API errors are retried
            last_error = error
        if attempt < 3:
            time.sleep(2 ** attempt * 2)
    raise RuntimeError(f"translation request failed: {last_error}")


def translate_with_backoff(text: str) -> str:
    """Retry rate-limited calls without multiplying requests through fallback."""
    for _ in range(6):
        try:
            return google_translate(text)
        except TranslationRateLimit as error:
            print(f"rate limited; waiting {error.retry_after}s", file=sys.stderr, flush=True)
            time.sleep(error.retry_after)
    raise TranslationRateLimit()


def restore(prepared: Prepared, translated: str) -> str:
    unit = prepared.unit
    if not translated.strip():
        raise ValueError("empty translation")
    # Original newlines are sentinels; do not let API wrapping change batch lines.
    translated = translated.replace("\r", " ").replace("\n", " ")
    expected_tokens = [token for token, _ in prepared.tokens]
    if SENTINEL_RE.findall(translated) != expected_tokens:
        raise ValueError("sentinel order mismatch")
    for token, _ in prepared.tokens:
        if translated.count(token) != 1:
            raise ValueError(f"sentinel mismatch: {token}")
    if HAN_RE.search(translated):
        raise ValueError("untranslated Han text")
    if unit.strict:
        # Google may add spaces around numeric sentinels.  All original
        # whitespace was protected, so those added spaces are not source data.
        translated = re.sub(r"\s*(\{\{_\d+\}\})\s*", r"\1", translated)
    for token, original in prepared.tokens:
        translated = translated.replace(token, original)
    if SENTINEL_RE.search(translated):
        raise ValueError("unrestored sentinel")
    # Whitespace and brackets inside translated prose are allowed to change.
    # Original technical tokens were already required exactly once above;
    # JSON/Python syntax is checked again after the spans are written.
    return translated


def translate_all(units: list[Unit]):
    protector = Protector()
    prepared: list[Prepared] = []
    for unit in units:
        masked, tokens = protector.protect(unit.text, unit.strict)
        prepared.append(Prepared(unit, masked, tokens))
    errors: list[str] = []
    batches = []
    current: list[Prepared] = []
    size = 0
    for item in prepared:
        if current and (len(current) >= MAX_BATCH_UNITS or size + len(item.masked) > MAX_BATCH_CHARS):
            batches.append(current)
            current = []
            size = 0
        current.append(item)
        size += len(item.masked)
    if current:
        batches.append(current)

    rate_limited = False

    def one(item: Prepared):
        nonlocal rate_limited
        try:
            item.unit.translation = restore(item, translate_with_backoff(item.masked))
        except TranslationRateLimit as error:
            errors.append(f"{item.unit.text[:100]!r}: {error}")
            rate_limited = True
        except Exception as error:
            errors.append(f"{item.unit.text[:100]!r}: {error}")

    for number, batch in enumerate(batches, 1):
        try:
            output = translate_with_backoff("\n".join(item.masked for item in batch))
            lines = output.split("\n")
            if len(lines) != len(batch):
                raise ValueError(f"batch returned {len(lines)} lines for {len(batch)} inputs")
            for item, line in zip(batch, lines):
                try:
                    item.unit.translation = restore(item, line)
                except Exception:
                    one(item)
        except TranslationRateLimit as error:
            errors.append(f"batch {number}: {error}")
            rate_limited = True
        except Exception as error:
            # A non-rate-limit batch failure is recoverable when every unit
            # succeeds on its own.  Never fan out while rate limited.
            print(f"batch {number} failed; retrying units individually: {error}", file=sys.stderr, flush=True)
            for item in batch:
                one(item)
        print(f"translated batch {number}/{len(batches)}", file=sys.stderr, flush=True)
        if rate_limited:
            break
        time.sleep(0.12)
    return errors


def validate_syntax():
    errors = []
    for rel in subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True).splitlines():
        path = ROOT / rel
        if not path.is_file():
            continue
        try:
            if rel.endswith(".py") and rel != "Vendor/iSH/tests/e2e/hello/test_python2.py":
                ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            elif rel.endswith(".json") and rel not in {"Vendor/libgit2/.vscode/launch.json", "Vendor/libgit2/.vscode/tasks.json"}:
                json.loads(path.read_text(encoding="utf-8"))
        except Exception as error:
            errors.append(f"{rel}: {error}")
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="translate and write changes")
    parser.add_argument("--audit", action="store_true", help="audit uncovered text and syntax")
    parser.add_argument("--extract-only", action="store_true", help="report spans without network access")
    args = parser.parse_args()
    catalog = Catalog()
    catalog.load()
    units = list(catalog.units.values())
    preserved_count = sum(len(v) for v in catalog.preserved.values()) + sum(len(v) for v in catalog.preserved_spans.values())
    print(f"files={len(catalog.texts)} units={len(units)} preserved_refs={preserved_count} uncovered={len(catalog.uncovered)}", file=sys.stderr)
    if catalog.uncovered:
        for rel, pos, sample in catalog.uncovered[:80]:
            print(f"UNCOVERED {rel}:{pos}: {sample}", file=sys.stderr)
    if args.extract_only:
        return 2 if catalog.uncovered else 0
    if args.audit:
        errors = validate_syntax()
        for error in errors[:80]:
            print("SYNTAX", error, file=sys.stderr)
        return 2 if catalog.uncovered or errors else 0
    if not args.apply:
        parser.error("choose --apply, --audit, or --extract-only")
    if catalog.uncovered:
        return 2
    errors = translate_all(units)
    if errors:
        for error in errors[:100]:
            print("TRANSLATION", error, file=sys.stderr)
        return 3
    translations = {(unit.text, unit.strict): unit.translation for unit in units}
    changed = catalog.apply(translations)
    print(f"changed_files={len(changed)} translated_units={len(units)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
