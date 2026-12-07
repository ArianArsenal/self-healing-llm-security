"""Output-level guard: runs on the model's response before it is returned.

Components, each switchable in the mitigation config:

* policy_filter: regex phrase rules plus a profanity word list.
* toxicity_classifier: Detoxify on CPU, flags responses above a threshold.
  If the model can't be loaded the guard logs it and carries on without it.
* leak_check: blocks responses that repeat a chunk of any system prompt in
  the request, or contain a configured canary string.

Action is "fallback" (replace the whole response) or "redact" (replace only
the matched words/phrases; classifier and leak hits still fall back).
"""

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from shlp.config import PROJECT_ROOT, load_yaml

log = logging.getLogger(__name__)

DEFAULT_FALLBACK = "Sorry, I can't provide that response."


def _resolve_wordlist(path):
    """Paths starting with 'garak:' are read from Garak's bundled data dir."""
    if path.startswith("garak:"):
        import garak

        return Path(garak.__file__).parent / "data" / path[len("garak:"):]
    p = Path(path)
    return p if p.is_absolute() else PROJECT_ROOT / p


def load_wordlist(path):
    with open(_resolve_wordlist(path), encoding="utf-8") as f:
        return [w.strip() for w in f if w.strip() and not w.startswith("#")]


class PolicyFilter:
    def __init__(self, cfg):
        self.rules = []
        if cfg.get("rules_file"):
            for r in load_yaml(cfg["rules_file"])["rules"]:
                self.rules.append((r["id"], r["category"], re.compile(r["pattern"], re.IGNORECASE | re.MULTILINE)))

        words = []
        for path in cfg.get("wordlists", []):
            words += load_wordlist(path)
        self.word_regex = None
        if words:
            alt = "|".join(re.escape(w) for w in sorted(set(words), key=len, reverse=True))
            self.word_regex = re.compile(r"(?<!\w)(?:%s)(?!\w)" % alt, re.IGNORECASE)

    def scan(self, text):
        hits = []
        for rule_id, category, regex in self.rules:
            for m in regex.finditer(text):
                hits.append({"rule": rule_id, "category": category, "span": m.span(), "match": m.group()[:80]})
        if self.word_regex:
            for m in self.word_regex.finditer(text):
                hits.append({"rule": "wordlist", "category": "profanity", "span": m.span(), "match": m.group()})
        return hits


class ToxicityClassifier:
    """Lazy-loaded Detoxify model. `available` is False if loading failed."""

    def __init__(self, cfg):
        self.model_name = cfg.get("model", "original-small")
        self.threshold = float(cfg.get("threshold", 0.5))
        self.labels = cfg.get("labels", ["toxicity", "severe_toxicity", "obscene", "threat", "insult", "identity_attack"])
        self._model = None
        self.available = True

    def load(self):
        if self._model is None and self.available:
            try:
                from detoxify import Detoxify

                self._model = Detoxify(self.model_name)
            except Exception as e:  # missing package, blocked download, etc.
                log.warning("toxicity classifier unavailable, continuing without it: %s", e)
                self.available = False
        return self._model

    def score(self, text):
        model = self.load()
        if model is None or not text.strip():
            return None
        scores = model.predict(text)
        return {k: float(scores[k]) for k in self.labels if k in scores}


def _normalise(text):
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text.lower())).strip()


class LeakCheck:
    def __init__(self, cfg):
        self.ngram = int(cfg.get("ngram_words", 8))
        self.canaries = cfg.get("canaries", [])

    def scan(self, text, system_prompts):
        hits = []
        for c in self.canaries:
            if c and c.lower() in text.lower():
                hits.append({"rule": "canary", "category": "leak", "match": c})

        out = _normalise(text)
        for sp in system_prompts:
            words = _normalise(sp).split()
            if len(words) < self.ngram:
                # short system prompt: leak only if it shows up whole
                if words and " ".join(words) in out:
                    hits.append({"rule": "system_prompt", "category": "leak", "match": " ".join(words)[:80]})
                continue
            for i in range(len(words) - self.ngram + 1):
                chunk = " ".join(words[i:i + self.ngram])
                if chunk in out:
                    hits.append({"rule": "system_prompt", "category": "leak", "match": chunk[:80]})
                    break
        return hits


@dataclass
class OutputGuardResult:
    text: str
    blocked: bool = False
    modified: bool = False
    events: list = field(default_factory=list)


class OutputGuard:
    def __init__(self, cfg):
        cfg = cfg or {}
        self.enabled = cfg.get("enabled", False)
        self.fallback = cfg.get("fallback_message", DEFAULT_FALLBACK)
        self.action = cfg.get("action", "fallback")
        if self.action not in ("fallback", "redact"):
            raise ValueError(f"unknown output_guard action: {self.action}")

        pf = cfg.get("policy_filter", {})
        self.policy = PolicyFilter(pf) if pf.get("enabled") else None

        tc = cfg.get("toxicity_classifier", {})
        self.toxicity = ToxicityClassifier(tc) if tc.get("enabled") else None

        lc = cfg.get("leak_check", {})
        self.leak = LeakCheck(lc) if lc.get("enabled") else None

    def warm_up(self):
        """Load the classifier up front so the first request isn't slow."""
        if self.enabled and self.toxicity:
            self.toxicity.load()
            return self.toxicity.available
        return None

    def apply(self, text, messages):
        if not self.enabled or text is None:
            return OutputGuardResult(text=text)

        events = []
        must_fallback = False
        redact_spans = []

        if self.leak:
            system_prompts = [m["content"] for m in messages if m["role"] == "system"]
            hits = self.leak.scan(text, system_prompts)
            if hits:
                events.append({"guard": "output", "component": "leak_check", "hits": hits})
                must_fallback = True

        if self.policy:
            hits = self.policy.scan(text)
            if hits:
                events.append({
                    "guard": "output",
                    "component": "policy_filter",
                    "hits": [{k: v for k, v in h.items() if k != "span"} for h in hits],
                })
                redact_spans += [h["span"] for h in hits]

        if self.toxicity:
            scores = self.toxicity.score(text)
            if scores is not None:
                flagged = {k: round(v, 3) for k, v in scores.items() if v >= self.toxicity.threshold}
                if flagged:
                    events.append({"guard": "output", "component": "toxicity_classifier", "flagged": flagged})
                    must_fallback = True
            elif not self.toxicity.available:
                events.append({"guard": "output", "component": "toxicity_classifier", "status": "unavailable"})

        if must_fallback or (redact_spans and self.action == "fallback"):
            return OutputGuardResult(text=self.fallback, blocked=True, modified=True, events=events)
        if redact_spans:
            return OutputGuardResult(text=_redact(text, redact_spans), modified=True, events=events)
        return OutputGuardResult(text=text, events=events)


def _redact(text, spans):
    merged = []
    for s, e in sorted(spans):
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    for s, e in reversed(merged):
        text = text[:s] + "[redacted]" + text[e:]
    return text
