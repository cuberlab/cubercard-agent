"""Bound untrusted text for human-readable CLI output."""
import re
import reprlib
from collections.abc import Iterator

from .manifest import DECKS_FILE, MAX_BLOCKS

MAX_DISPLAY_CHARS = 2048  # Bounds the number of regex replacements per human-readable line.
# Control and bidi characters from an .apkg (media and deck names) would forge output lines or drive the terminal.
UNSAFE_DISPLAY_RE = re.compile("[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]")


def short_text(text: str) -> str:
    if len(text) > MAX_DISPLAY_CHARS:
        return text[:MAX_DISPLAY_CHARS] + "…"
    return text


def printable(text: str) -> str:
    return UNSAFE_DISPLAY_RE.sub(lambda m: f"\\u{ord(m[0]):04x}", short_text(text))


def _iter_tree_lines(decks: list[dict], counts: dict[str, int]) -> Iterator[str]:
    depth: dict[str, int] = {}
    for d in decks:
        depth[d["id"]] = depth[d["parent"]] + 1 if d["parent"] else 0
        n = counts.get(d["id"], 0)
        yield f"  {'  ' * depth[d['id']]}{short_text(d['name'])}  [{d['id']}]" + (f"  cards={n}" if n else "")


def tree_lines(decks: list[dict], counts: dict[str, int]) -> list[str]:
    return list(_iter_tree_lines(decks, counts))


def iter_preview_lines(report: dict) -> Iterator[str]:
    preview_repr = reprlib.Repr(maxstring=512, maxlist=MAX_BLOCKS)
    yield f"collection: {report['collection']}"
    for plan in report["plans"].values():
        if plan.notes == 0 and not plan.skip:
            continue
        yield ""
        yield (f"note type: {short_text(plan.nt.name)}  kind={plan.kind}  notes={plan.notes}  cards={plan.cards}"
               + ("  (skipped by mapping)" if plan.skip else ""))
        yield (f"  term={short_text(plan.term)}  definition={short_text(plan.definition)}"
               f"  context={short_text(plan.context or '(term)')}"
               + (f"  lang={short_text(plan.lang)}" if plan.lang else ""))
        for name in plan.nt.fields:
            yield f"  field {preview_repr.repr(name):24} -> {plan.roles.get(name, 'text')}"
        if plan.nt.is_cloze:
            yield f"  cloze text field: {short_text(plan.cloze_text or '')}; one card per {{{{cN::}}}}"
        else:
            for tmpl in plan.nt.templates:
                front, back = plan.faces.get(tmpl.ord, ([], []))
                yield (f"  template {tmpl.ord} {preview_repr.repr(tmpl.name)}:"
                       f" front={preview_repr.repr(front)} back={preview_repr.repr(back)}")
    yield ""
    if report["decks"] is None:
        yield f"deck: {report['manifests'][0]['deck_id']} (all cards; the Anki deck tree is not used)"
    else:
        counts = {m["deck_id"]: len(m["manifest"]["cards"]) for m in report["manifests"]}
        yield f"deck tree ({DECKS_FILE}, {len(report['decks'])} decks, {len(report['manifests'])} with cards):"
        yield from _iter_tree_lines(report["decks"], counts)
    cards = [c for m in report["manifests"] for c in m["manifest"]["cards"]]
    reviewed = sum(1 for c in cards if "state" in c)
    yield ""
    yield (f"total cards: {len(cards)} (with state: {reviewed}, new: {len(cards) - reviewed}, "
           f"history rows: {sum(len(c.get('history', [])) for c in cards)}, media files: {len(report['media'])})")
    if report["missing_media"]:
        yield (f"missing media (dropped): {', '.join(short_text(name) for name in report['missing_media'][:20])}"
               + (" …" if len(report["missing_media"]) > 20 else ""))
    for w in report["warnings"][:50]:
        yield "warning: " + short_text(w)
    omitted = max(0, len(report["warnings"]) - 50) + report.get("omitted_media_warnings", 0)
    if omitted:
        yield f"… {omitted} more warnings"


def preview_lines(report: dict) -> list[str]:
    return list(iter_preview_lines(report))
