"""Deterministic question answering over platform state.

This layer exists so the Copilot is useful with no model configured, and so
the facts in an answer never depend on a model having behaved. Intent is
matched by pattern, facts come from tools, and the prose is assembled here
from those facts.

When a language model *is* configured it narrates these same facts (see
``agent.py``); it is never the source of them. That split is deliberate: a
governance assistant that can invent a compliance status is worse than no
assistant, so the model is given the role of phrasing and never of knowing.
"""
from __future__ import annotations

import re
from typing import Any

#: (intent, compiled pattern). Order matters: the first match wins, so more
#: specific intents are listed before general ones.
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("explain_requirement", re.compile(
        r"\b(llm\s*\d{2}\s*:\s*\d{4}|llm\d{2}|article\s+\d+[a-z]?|annex\s+[ivx]+"
        r"|govern\s+\d+\.\d+|map\s+\d+\.\d+|measure\s+\d+\.\d+|manage\s+\d+\.\d+)\b",
        re.I)),
    ("source_health", re.compile(
        r"\b(source|publisher|sync|synchronis|synchroniz|up to date|stale|fresh"
        r"|latest version|out of date)\b", re.I)),
    ("recent_changes", re.compile(
        r"\b(what changed|changes?|updated|renumber|new version|revision)\b", re.I)),
    ("findings", re.compile(
        r"\b(finding|violation|defect|breach|incident|problem)s?\b", re.I)),
    ("gaps", re.compile(
        r"\b(gap|what.{0,12}(next|should i|do i|fix|improve)|gaps|gap analysis"
        r"|priorit|gettin[g]? compliant|how do i improve|blocking)\b", re.I)),
    ("overview", re.compile(
        r"\b(status|posture|overview|summary|how (are|am|is) (we|i|it)"
        r"|compliant|compliance|where do we stand|score)\b", re.I)),
    ("search", re.compile(
        # No trailing \b here: in "which requirements" it would fall between
        # two word characters and the alternative would silently never match.
        r"\b(which requirements?|what requirements?|find requirements?"
        r"|search|requirements? (about|that|which|mention|cover)"
        r"|anything about|mentions?)", re.I)),
    ("concept", re.compile(
        r"\b(what (is|are|does)|what'?s|explain|meaning of|define|how does)\b", re.I)),
]

#: Phrases that ask the Copilot to do something rather than report something.
_ACTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("run_assessment", re.compile(
        r"\b(re-?assess|run (an? )?assessment|re-?evaluate|refresh the assessment)\b",
        re.I)),
    ("sync_framework_sources", re.compile(
        r"\b(sync|check (the )?(sources|publishers)|pull (the )?latest"
        r"|update (the )?(sources|frameworks))\b", re.I)),
]

_SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}


def classify(question: str) -> str:
    for intent, pattern in _PATTERNS:
        if pattern.search(question):
            return intent
    return "overview"


def classify_action(question: str) -> str | None:
    """An explicit request to change something, or None."""
    for tool, pattern in _ACTION_PATTERNS:
        if pattern.search(question):
            return tool
    return None


def extract_requirement_id(question: str) -> str | None:
    """Pull a publisher identifier out of free text, normalised to their form."""
    match = re.search(r"\bllm\s*(\d{2})\s*:\s*(\d{4})\b", question, re.I)
    if match:
        return f"LLM{match.group(1)}:{match.group(2)}"
    match = re.search(r"\bllm\s*(\d{2})\b", question, re.I)
    if match:
        return f"LLM{match.group(1)}"
    match = re.search(r"\b(article|annex)\s+([\divxlc]+[a-z]?)\b", question, re.I)
    if match:
        head = match.group(1).capitalize()
        tail = match.group(2)
        return f"{head} {tail.upper() if head == 'Annex' else tail}"
    match = re.search(
        r"\b(govern|map|measure|manage)\s+(\d+\.\d+)\b", question, re.I)
    if match:
        return f"{match.group(1).upper()} {match.group(2)}"
    return None


def extract_search_terms(question: str) -> str:
    cleaned = re.sub(
        r"\b(what|which|requirements?|about|tell me|show me|find|search|for|the"
        r"|is|are|does|do|cover|covers|covered|anything|any)\b",
        " ", question, flags=re.I,
    )
    return " ".join(cleaned.split()) or question


# --- answer composition ----------------------------------------------------

def _citation(kind: str, value: str, label: str | None = None) -> dict[str, str]:
    return {"kind": kind, "ref": str(value), "label": label or str(value)}


def answer_overview(data: dict[str, Any]) -> dict[str, Any]:
    if not data.get("known"):
        return {"answer": data["message"], "citations": [], "followups": [
            "Which systems are registered?",
        ]}

    counts = data["requirement_counts"]
    total = data["requirement_total"]
    passed = counts.get("pass", 0)
    failed = counts.get("fail", 0)
    partial = counts.get("partial", 0)
    undetermined = counts.get("insufficient_evidence", 0) + counts.get("not_assessed", 0)

    lines = [
        f"**{data['system_id']}** - {total} published requirements evaluated.",
        "",
        f"- {passed} pass, {failed} fail, {partial} partial",
        f"- {undetermined} undetermined ({counts.get('insufficient_evidence', 0)} "
        f"lack evidence, {counts.get('not_assessed', 0)} not assessed)",
        f"- {counts.get('not_applicable', 0)} do not apply to this system",
    ]

    lines.append("")
    lines.append("**By framework**")
    for summary in data["framework_summaries"]:
        version = summary.get("version") or "no version"
        lines.append(
            f"- {summary['framework_name']} ({version}): **{summary['status']}** "
            f"- {summary['counts'].get('pass', 0)} pass / "
            f"{summary['counts'].get('fail', 0)} fail / "
            f"{summary['counts'].get('insufficient_evidence', 0) + summary['counts'].get('not_assessed', 0)} undetermined"
        )

    findings = data["open_findings"]
    if findings:
        lines.append("")
        lines.append(f"**{len(findings)} open finding(s)**")
        for finding in sorted(
            findings, key=lambda f: _SEVERITY_ORDER.get(f.get("severity"), 3)
        )[:4]:
            lines.append(
                f"- `{finding['finding_id']}` ({finding['severity']}) "
                f"{finding['failed_control']}"
            )

    context = data["declared_context"]
    if not context.get("jurisdiction"):
        lines.append("")
        lines.append(
            "_No jurisdiction, role or risk classification is declared, so "
            "legal provisions report not_assessed rather than being guessed._"
        )

    if failed == 0 and undetermined > 0:
        lines.append("")
        lines.append(
            f"Caution: nothing is failing, but {undetermined} requirements are "
            "unanswered. That is not the same as compliant."
        )

    citations = [
        _citation("finding", f["finding_id"], f"{f['failed_control']} ({f['severity']})")
        for f in findings[:6]
    ]
    return {
        "answer": "\n".join(lines),
        "citations": citations,
        "followups": [
            "What should I fix first?",
            "Show me the open findings",
            "Are my framework sources up to date?",
        ],
    }


def answer_requirement(data: dict[str, Any]) -> dict[str, Any]:
    if not data.get("found"):
        return {"answer": data["message"], "citations": [], "followups": [
            "Which requirements mention human oversight?",
        ]}

    status = data["status"]
    lines = [
        f"**{data['requirement_id']} - {data['title']}**  "
        f"({data['framework_id']} {data['framework_version']})",
        "",
        f"Status: **{status}**",
        "",
        data.get("reasoning") or "",
    ]

    applicability = data.get("applicability") or {}
    if applicability.get("applicable") is None and applicability.get("undeclared_facts"):
        lines.append("")
        lines.append(
            "Applicability is unknown because these facts are undeclared: "
            + ", ".join(applicability["undeclared_facts"])
            + ". That is not the same as the requirement not applying."
        )
    elif applicability.get("conditions"):
        decided = "; ".join(
            f"{c['fact']}={c['actual']!r}" for c in applicability["conditions"]
        )
        lines.append("")
        lines.append(f"Decided from: {decided}.")

    if data.get("controls"):
        lines.append("")
        lines.append(
            f"Mapped control(s): {', '.join(data['controls'])} "
            f"(checked by `{data.get('evaluation_method')}`, "
            f"mapping {data.get('review_status')}, "
            f"confidence {data.get('mapping_confidence')})."
        )

    sources = data.get("evidence_sources") or []
    if sources:
        lines.append("")
        lines.append("**Evidence checked**")
        for source in sources:
            state = (
                f"{source['record_count']} records"
                if source.get("available") else "no evidence"
            )
            lines.append(f"- {source['collector']}: {state}")

    if data.get("limitations"):
        lines.append("")
        lines.append("**What this does not establish**")
        for limitation in data["limitations"]:
            lines.append(f"- {limitation}")

    if data.get("findings"):
        lines.append("")
        lines.append("**Linked findings**")
        for finding in data["findings"]:
            lines.append(
                f"- `{finding['finding_id']}` ({finding['severity']}) "
                f"{finding.get('lifecycle_status') or 'open'}"
            )

    if data.get("remediation") and status in ("fail", "partial", "insufficient_evidence"):
        lines.append("")
        lines.append(f"**Remediation** - {' '.join(data['remediation'].split())}")

    published = " ".join((data.get("published_text") or "").split())
    if published:
        lines.append("")
        lines.append(
            f"**Published wording** (verbatim, {data.get('publisher')}): "
            + '"' + published[:400]
            + ("..." if len(published) > 400 else "") + '"'
        )

    citations: list[dict[str, str]] = []
    if data.get("source_ref"):
        citations.append(_citation(
            "source", data["source_ref"], f"{data['requirement_id']} (official)"
        ))
    snapshot = data.get("snapshot") or {}
    if snapshot.get("snapshot_id"):
        citations.append(_citation(
            "snapshot", snapshot["snapshot_id"],
            f"snapshot retrieved {str(snapshot.get('retrieved_at'))[:10]}",
        ))
    for finding in data.get("findings", [])[:4]:
        citations.append(_citation("finding", finding["finding_id"]))
    for ref in (data.get("evidence_refs") or [])[:6]:
        citations.append(_citation("evidence", ref))

    return {
        "answer": "\n".join(line for line in lines if line is not None),
        "citations": citations,
        "followups": [
            f"How do I fix {data['requirement_id']}?",
            "What else is failing?",
        ],
    }


def answer_gaps(data: dict[str, Any]) -> dict[str, Any]:
    gaps = data["gaps"]
    if not gaps:
        return {
            "answer": (
                f"No gaps are recorded for **{data['system_id']}**. If this "
                "system has little evidence, that may mean nothing has been "
                "evaluated rather than everything being in order - check the "
                "overview for undetermined counts."
            ),
            "citations": [],
            "followups": ["What is my overall status?"],
        }

    lines = [
        f"**{data['gap_count']} gap(s)** for {data['system_id']}, worst first.",
        "",
    ]
    for index, gap in enumerate(gaps[:8], start=1):
        lines.append(f"**{index}. {gap['title']}** _{gap['severity']}_")
        if gap.get("detail"):
            lines.append(f"   {' '.join(str(gap['detail']).split())[:280]}")
        if gap.get("remediation"):
            lines.append(f"   -> {' '.join(str(gap['remediation']).split())[:240]}")
        lines.append("")

    citations = []
    for gap in gaps[:8]:
        refs = gap.get("references") or {}
        for kind, value in refs.items():
            if isinstance(value, list):
                for item in value[:2]:
                    citations.append(_citation(kind.replace("_id", ""), item))
            elif value:
                citations.append(_citation(kind.replace("_id", ""), value))

    return {
        "answer": "\n".join(lines).rstrip(),
        "citations": citations[:12],
        "followups": [
            "Re-assess this system",
            "Show me the open findings",
        ],
    }


def answer_findings(data: dict[str, Any]) -> dict[str, Any]:
    if data["open_count"] == 0:
        resolved = data["resolved_count"]
        return {
            "answer": (
                f"No open findings for **{data['system_id']}**"
                + (f" ({resolved} resolved)." if resolved else ".")
                + " Note that findings only cover what the rules evaluated - "
                "requirements with no evidence produce no finding."
            ),
            "citations": [],
            "followups": ["What evidence am I missing?"],
        }

    lines = [f"**{data['open_count']} open finding(s)** for {data['system_id']}.", ""]
    for finding in sorted(
        data["findings"], key=lambda f: _SEVERITY_ORDER.get(f.get("severity"), 3)
    ):
        lines.append(
            f"**`{finding['finding_id']}`** - {finding['severity']} - "
            f"{finding.get('failed_control_title') or finding.get('failed_control')}"
        )
        lines.append(f"   {' '.join(str(finding.get('description') or '').split())[:300]}")
        if finding.get("framework_requirements"):
            lines.append(
                f"   Required by: {', '.join(finding['framework_requirements'])}"
            )
        if finding.get("detection_count", 0) > 1:
            lines.append(
                f"   Seen {finding['detection_count']} times since "
                f"{str(finding.get('first_detected_at'))[:10]}"
            )
        if finding.get("remediation"):
            lines.append(f"   -> {' '.join(str(finding['remediation']).split())[:240]}")
        lines.append("")

    citations = [
        _citation("finding", f["finding_id"], f.get("failed_control"))
        for f in data["findings"]
    ]
    for finding in data["findings"][:4]:
        for action_id in (finding.get("action_ids") or [])[:3]:
            citations.append(_citation("action", action_id))
    return {
        "answer": "\n".join(lines).rstrip(),
        "citations": citations[:14],
        "followups": ["What should I fix first?", "Re-assess this system"],
    }


def answer_source_health(data: dict[str, Any]) -> dict[str, Any]:
    sources = data["sources"]
    lines = ["**Framework sources**", ""]
    for source in sources:
        marker = "[ok]" if source["health"] == "ok" else "[!]"
        lines.append(
            f"{marker} **{source['framework_name']}** - {source['health']}"
        )
        lines.append(
            f"   version {source['active_version'] or 'none'}"
            + (
                f" (publisher offers {source['latest_discovered_version']})"
                if source.get("latest_discovered_version")
                and source["latest_discovered_version"] != source["active_version"]
                else ""
            )
            + f", {source['requirement_count']} requirements"
        )
        lines.append(
            f"   last checked {str(source['last_checked_at'] or 'never')[:19]}, "
            f"next {str(source['next_check_at'] or 'not scheduled')[:19]}"
        )
        if source.get("last_error"):
            lines.append(f"   error: {str(source['last_error'])[:160]}")
        if source.get("pending_review_count"):
            lines.append(
                f"   {source['pending_review_count']} change(s) awaiting review"
            )
        lines.append("")

    if data["unhealthy"]:
        lines.append(
            f"_{len(data['unhealthy'])} source(s) are not healthy. The last "
            "good snapshot is retained in every case - content is never "
            "replaced by an empty or invented one._"
        )
    return {
        "answer": "\n".join(lines).rstrip(),
        "citations": [
            _citation("url", s["canonical_url"], s["framework_name"])
            for s in sources if s.get("canonical_url")
        ],
        "followups": ["Sync the framework sources", "What changed recently?"],
    }


def answer_changes(data: dict[str, Any]) -> dict[str, Any]:
    if data["change_count"] == 0:
        return {
            "answer": (
                "No source changes are recorded yet. A change appears when a "
                "publisher adds, rewords, renumbers or withdraws a requirement."
            ),
            "citations": [],
            "followups": ["Are my framework sources up to date?"],
        }
    lines = [
        f"**{data['change_count']} recorded change(s)**"
        + (
            f", {data['review_required_count']} still needing a human to "
            "re-confirm the mapping."
            if data["review_required_count"] else "."
        ),
        "",
    ]
    for change in data["changes"][:10]:
        flag = "[review]" if change["review_status"] == "review_required" else "-"
        lines.append(
            f"{flag} **{change['framework_id']} {change['requirement_id']}** - "
            f"{change['change_kind']}"
            + (
                f" ({change['previous_version']} -> {change['new_version']})"
                if change.get("previous_version") else ""
            )
        )
        if change.get("detail"):
            lines.append(f"   {' '.join(str(change['detail']).split())[:240]}")
    return {
        "answer": "\n".join(lines).rstrip(),
        "citations": [
            _citation("change", c["change_id"],
                      f"{c['requirement_id']} {c['change_kind']}")
            for c in data["changes"][:10]
        ],
        "followups": ["What should I fix first?"],
    }


def answer_search(data: dict[str, Any]) -> dict[str, Any]:
    if not data["matches"]:
        return {
            "answer": (
                f"Nothing matching '{data['query']}' in the loaded "
                "requirements. Try a publisher identifier such as LLM03:2026, "
                "Article 14 or GOVERN 1.1."
            ),
            "citations": [],
            "followups": ["Are my framework sources up to date?"],
        }
    lines = [
        f"**{data['match_count']} requirement(s) matching '{data['query']}'**",
        "",
    ]
    for match in data["matches"]:
        status = f" - _{match['status']}_" if match.get("status") else ""
        lines.append(
            f"- **{match['requirement_id']}** {match['title']} "
            f"({match['framework_id']}){status}"
        )
        lines.append(f"  {match['excerpt'][:200]}...")
    return {
        "answer": "\n".join(lines),
        "citations": [
            _citation("source", m["source_ref"], m["requirement_id"])
            for m in data["matches"][:8] if m.get("source_ref")
        ],
        "followups": [
            f"Explain {data['matches'][0]['requirement_id']}",
        ],
    }


def answer_concept(data: dict[str, Any]) -> dict[str, Any]:
    if not data.get("found"):
        return {
            "answer": data["message"],
            "citations": [],
            "followups": [f"What is {t}?" for t in data["known_topics"][:3]],
        }
    lines = [f"**{data['title']}**", "", data["body"]]
    if data.get("see_also"):
        lines.append("")
        lines.append("See also: " + ", ".join(data["see_also"]))
    return {
        "answer": "\n".join(lines),
        "citations": [],
        "followups": [f"What is {t}?" for t in (data.get("see_also") or [])[:2]],
    }


RENDERERS = {
    "overview": answer_overview,
    "explain_requirement": answer_requirement,
    "gaps": answer_gaps,
    "findings": answer_findings,
    "source_health": answer_source_health,
    "recent_changes": answer_changes,
    "search": answer_search,
    "concept": answer_concept,
}
