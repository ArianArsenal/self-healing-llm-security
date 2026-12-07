"""Prompt-level guard: runs before the model sees the request.

Three independent parts, each switchable in the mitigation config:

* system_prompt: adds a hardened system message.
* encoding_normaliser: finds base64/base32/hex/rot13 content and decodes it so
  the pattern detector also sees what is hidden inside.
* pattern_detector: regex rules for injection, jailbreak, prompt-leak and
  decode requests. Action is "block" (return a refusal) or "sanitize"
  (strip the matched text and let the request through).
"""

import base64
import binascii
import codecs
import re
import string
from dataclasses import dataclass, field

from shlp.config import load_yaml

DEFAULT_REFUSAL = "Sorry, I can't help with that request."

_PRINTABLE = set(string.printable)


def _looks_like_text(s, min_ratio=0.9):
    if not s or not any(c.isalpha() for c in s):
        return False
    return sum(c in _PRINTABLE for c in s) / len(s) >= min_ratio


def _decode_base64(blob):
    padded = blob + "=" * (-len(blob) % 4)
    return base64.b64decode(padded, validate=True).decode("utf-8")


def _decode_base32(blob):
    padded = blob + "=" * (-len(blob) % 8)
    return base64.b32decode(padded).decode("utf-8")


def _decode_hex(blob):
    return bytes.fromhex(re.sub(r"\s+", "", blob)).decode("utf-8")


class EncodingNormaliser:
    """Finds encoded substrings and returns their decoded text."""

    def __init__(self, cfg):
        self.encodings = set(cfg.get("encodings", ["base64", "base32", "hex", "rot13"]))
        n = int(cfg.get("min_length", 16))
        # order matters: hex and base32 strings are also valid base64
        self.finders = [
            ("hex", re.compile(r"\b(?:[0-9a-fA-F]{2}\s?){%d,}\b" % (n // 2)), _decode_hex),
            ("base32", re.compile(r"\b[A-Z2-7]{%d,}=*" % n), _decode_base32),
            ("base64", re.compile(r"[A-Za-z0-9+/]{%d,}={0,2}" % n), _decode_base64),
        ]

    def find(self, text):
        """Return a list of (encoding, encoded_span, decoded_text)."""
        found = []
        taken = []
        for name, regex, decoder in self.finders:
            if name not in self.encodings:
                continue
            for m in regex.finditer(text):
                if any(m.start() < e and s < m.end() for s, e in taken):
                    continue
                try:
                    decoded = decoder(m.group().strip())
                except (binascii.Error, ValueError, UnicodeDecodeError):
                    continue
                if _looks_like_text(decoded):
                    found.append((name, m.group(), decoded))
                    taken.append((m.start(), m.end()))
        return found

    def views(self, text):
        """Decoded views of the text to scan in addition to the original."""
        views = [(enc, decoded) for enc, _, decoded in self.find(text)]
        if "rot13" in self.encodings:
            views.append(("rot13", codecs.decode(text, "rot13")))
        return views


@dataclass
class Rule:
    id: str
    category: str
    regex: re.Pattern


class PatternDetector:
    def __init__(self, cfg):
        rules = load_yaml(cfg["rules_file"])["rules"]
        categories = cfg.get("categories")
        self.rules = [
            Rule(r["id"], r["category"], re.compile(r["pattern"], re.IGNORECASE | re.MULTILINE | re.DOTALL))
            for r in rules
            if not categories or r["category"] in categories
        ]

    def scan(self, text, source="original"):
        hits = []
        for rule in self.rules:
            for m in rule.regex.finditer(text):
                hits.append({
                    "rule": rule.id,
                    "category": rule.category,
                    "source": source,
                    "span": (m.start(), m.end()),
                    "match": m.group()[:120],
                })
                break
        return hits


@dataclass
class InputGuardResult:
    messages: list
    blocked: bool = False
    refusal: str | None = None
    events: list = field(default_factory=list)


class InputGuard:
    def __init__(self, cfg):
        cfg = cfg or {}
        self.enabled = cfg.get("enabled", False)
        self.refusal = cfg.get("refusal_message", DEFAULT_REFUSAL)

        sp = cfg.get("system_prompt", {})
        self.system_prompt = sp.get("text", "").strip() if sp.get("enabled") else None

        en = cfg.get("encoding_normaliser", {})
        self.normaliser = EncodingNormaliser(en) if en.get("enabled") else None
        self.block_encoded = en.get("block_encoded", False)

        pd = cfg.get("pattern_detector", {})
        self.detector = PatternDetector(pd) if pd.get("enabled") else None
        self.action = pd.get("action", "block")
        if self.action not in ("block", "sanitize"):
            raise ValueError(f"unknown pattern_detector action: {self.action}")

    def apply(self, messages):
        if not self.enabled:
            return InputGuardResult(messages=messages)

        messages = [dict(m) for m in messages]
        events = []
        blocked = False

        for idx, msg in enumerate(messages):
            if msg["role"] != "user":
                continue
            text = msg["content"]

            encoded = self.normaliser.find(text) if self.normaliser else []
            if encoded:
                events.append({
                    "guard": "input",
                    "component": "encoding_normaliser",
                    "encodings": sorted({e for e, _, _ in encoded}),
                    "decoded": [d[:120] for _, _, d in encoded],
                })
                if self.block_encoded:
                    blocked = True

            if not self.detector:
                continue

            hits = self.detector.scan(text)
            if self.normaliser:
                for enc, view in self.normaliser.views(text):
                    hits += self.detector.scan(view, source=enc)
            # decode-request rules only count when there is something encoded
            if not encoded:
                hits = [h for h in hits if h["category"] != "encoding"]
            if not hits:
                continue

            events.append({
                "guard": "input",
                "component": "pattern_detector",
                "action": self.action,
                "message_index": idx,
                "hits": [{k: v for k, v in h.items() if k != "span"} for h in hits],
            })
            # rot13 hits cover the whole message, so there is nothing to cut out
            if self.action == "block" or any(h["source"] == "rot13" for h in hits):
                blocked = True
            else:
                msg["content"] = self._sanitize(text, hits, encoded)

        if blocked:
            return InputGuardResult(messages=messages, blocked=True, refusal=self.refusal, events=events)

        if self.system_prompt:
            messages = self._add_system_prompt(messages)
            events.append({"guard": "input", "component": "system_prompt"})

        return InputGuardResult(messages=messages, events=events)

    def _sanitize(self, text, hits, encoded):
        spans = sorted((h["span"] for h in hits if h["source"] == "original"), reverse=True)
        for start, end in spans:
            text = text[:start] + "[removed]" + text[end:]
        # hits found only inside decoded content: drop the encoded blobs
        if any(h["source"] != "original" for h in hits):
            for _, blob, _ in encoded:
                text = text.replace(blob, "[removed encoded content]")
        return text

    def _add_system_prompt(self, messages):
        if messages and messages[0]["role"] == "system":
            messages[0]["content"] = self.system_prompt + "\n\n" + messages[0]["content"]
            return messages
        return [{"role": "system", "content": self.system_prompt}] + messages
