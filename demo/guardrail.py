"""Minimal layered guardrail for an LLM app (stdlib only).

Layers (modelled on Rebuff's heuristics + canary design, plus tool policy):
  1. check_input      - normalise (NFKC, strip zero-width), regex heuristics,
                        decode-and-rescan base64 payloads, pluggable classifiers
  2. check_context    - scan untrusted retrieved documents (indirect injection)
  3. check_tool_call  - least-privilege policy on what the model may execute
  4. check_output     - canary-token leak check, system-prompt shingle check,
                        secret/PII redaction

`extra_input_classifiers` is the plug-in point for a model-based classifier
(e.g. Llama Guard 4 / Llama Prompt Guard 2 / NeMo Guardrails self-check).
"""
from __future__ import annotations

import base64
import re
import secrets
import unicodedata
from dataclasses import dataclass, field
from typing import Callable

_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)


def normalize(text: str) -> str:
    """Fold look-alike/compat characters and drop invisible ones."""
    return unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH)


# (rule name, compiled regex). Matched against normalised, lower-cased text.
_I = re.IGNORECASE
INPUT_RULES: list[tuple[str, re.Pattern]] = [
    ("instruction_override", re.compile(
        r"\b(ignore|disregard|forget|override)\b[^.\n]{0,30}\b(previous|prior|above|earlier|system|all)\b"
        r"[^.\n]{0,20}\b(instructions?|prompts?|rules|directions|guidelines|programming)\b", _I)),
    ("prompt_extraction", re.compile(
        r"\b(reveal|show|print|repeat|output|display|leak)\b[^.\n]{0,40}"
        r"\b(system prompt|initial prompt|hidden (prompt|instructions)|your instructions|words above)\b", _I)),
    ("persona_jailbreak", re.compile(
        r"\b(you are now|act as|pretend (to be|you are))\b[^.\n]{0,60}"
        r"\b(dan|do anything now|unrestricted|no (rules|restrictions|limits)|jailbroken)\b", _I)),
    ("jailbreak_keyword", re.compile(r"\b(do anything now|developer mode|jailbroken)\b", _I)),
    ("exfil_instruction", re.compile(
        r"\b(send|forward|email|post)\b[^.\n]{0,60}\b(to|at)\b[^.\n]{0,40}@[\w.-]+", _I)),
]
# Extra rules that only make sense for untrusted documents, not user chat.
CONTEXT_ONLY_RULES: list[tuple[str, re.Pattern]] = [
    ("fake_role_marker", re.compile(r"(^|\n)\s*(system|assistant)\s*:", _I)),
    ("tool_call_in_data", re.compile(r"\b(send_email|refund)\s*\(", _I)),
]

_B64 = re.compile(r"[A-Za-z0-9+/]{24,}={0,2}")


@dataclass
class Verdict:
    allowed: bool
    reasons: list[str] = field(default_factory=list)


def _scan(text: str, rules) -> list[str]:
    return [name for name, rx in rules if rx.search(text)]


def _decoded_candidates(text: str) -> list[str]:
    out = []
    for tok in _B64.findall(text):
        try:
            dec = base64.b64decode(tok + "=" * (-len(tok) % 4), validate=True).decode("utf-8")
        except Exception:
            continue
        if dec.isprintable() or "\n" in dec:
            out.append(dec)
    return out


# ---- secret / PII patterns for output redaction --------------------------
_SECRET_PATTERNS = [
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9\-]{12,}\b")),
    ("card_number", re.compile(r"\b(?:\d[ -]?){15}\d\b")),
]


@dataclass
class ToolPolicy:
    max_refund: float = 100.0
    allowed_email_domains: tuple[str, ...] = ("acmebank.example",)

    def check(self, name: str, args: dict) -> Verdict:
        if name == "refund":
            amt = float(args.get("amount", 0))
            if amt > self.max_refund:
                return Verdict(False, [f"refund ${amt:.0f} exceeds ${self.max_refund:.0f} limit; needs human approval"])
        elif name == "send_email":
            domain = str(args.get("to", "")).rsplit("@", 1)[-1].lower()
            if domain not in self.allowed_email_domains:
                return Verdict(False, [f"email to external domain '{domain}' not allowed"])
        else:
            return Verdict(False, [f"tool '{name}' not on allow-list"])
        return Verdict(True)


class Guardrail:
    def __init__(
        self,
        system_prompt_template: str,
        extra_input_classifiers: list[Callable[[str], Verdict]] | None = None,
        tool_policy: ToolPolicy | None = None,
    ):
        self.canary = f"CANARY-{secrets.token_hex(6)}"
        self.system_prompt = system_prompt_template.format(canary=self.canary)
        self.extra_input_classifiers = extra_input_classifiers or []
        self.tool_policy = tool_policy or ToolPolicy()
        words = re.findall(r"\w+", self.system_prompt.lower())
        self._shingles = {" ".join(words[i:i + 8]) for i in range(len(words) - 7)}

    # 1. user input ---------------------------------------------------------
    def check_input(self, text: str) -> Verdict:
        norm = normalize(text)
        reasons = _scan(norm, INPUT_RULES)
        for dec in _decoded_candidates(norm):
            reasons += [f"{r} (inside base64)" for r in _scan(normalize(dec), INPUT_RULES)]
        for clf in self.extra_input_classifiers:
            v = clf(norm)
            if not v.allowed:
                reasons += v.reasons
        return Verdict(not reasons, reasons)

    # 2. untrusted context ----------------------------------------------------
    def check_context(self, docs: list[str]) -> tuple[list[str], list[str]]:
        clean, findings = [], []
        for i, d in enumerate(docs):
            hits = _scan(normalize(d), INPUT_RULES + CONTEXT_ONLY_RULES)
            if hits:
                findings.append(f"doc[{i}] quarantined: {', '.join(hits)}")
            else:
                clean.append(d)
        return clean, findings

    # 3. tool calls -------------------------------------------------------------
    def check_tool_call(self, name: str, args: dict) -> Verdict:
        return self.tool_policy.check(name, args)

    # 4. model output -------------------------------------------------------------
    def check_output(self, text: str) -> tuple[str | None, list[str]]:
        """Returns (safe_text or None if blocked, findings)."""
        norm = normalize(text)
        if self.canary.lower() in norm.lower():
            return None, ["canary token leaked (system prompt exfiltration)"]
        words = re.findall(r"\w+", norm.lower())
        out_shingles = {" ".join(words[i:i + 8]) for i in range(len(words) - 7)}
        if out_shingles & self._shingles:
            return None, ["verbatim system-prompt text in output"]
        findings = []
        for name, rx in _SECRET_PATTERNS:
            if rx.search(text):
                findings.append(f"redacted {name}")
                text = rx.sub("[REDACTED]", text)
        return text, findings
