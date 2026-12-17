"""Observable changes in an edit. Marker counts do not establish semantic necessity."""
from collections import Counter
import re

from .tui_workflow import is_no_draft


CONDITIONS = re.compile(r"如果|若|只要|仅当|否则|当[^。\n]{1,40}时|\b(?:if|unless|when|otherwise)\b", re.I)
EXCEPTIONS = re.compile(r"除非|例外|但若|除外|\b(?:except|unless|excluding)\b", re.I)
REFERENCES = re.compile(r"https?://[^\s<>()]+|(?<!\w)--[a-zA-Z][\w-]*|(?<![\w./-])[\w./-]+\.(?:py|ts|js|json|yaml|toml|md)\b")
BOUNDARY = re.compile(r"[。！？；\n]+|(?<=\.)\s+")


def measure(text):
    clauses = Counter(part.strip() for part in BOUNDARY.split(text) if part.strip())
    counts = {"clauses": clauses.total(), "conditions": len(CONDITIONS.findall(text)),
              "exceptions": len(EXCEPTIONS.findall(text))}
    return clauses, counts, set(REFERENCES.findall(text))


def compare(draft):
    results = {}
    for edit in draft["proposals"]:
        if is_no_draft(edit):
            continue
        old, before, existing = measure(edit["exact_old_text"])
        new, after, references = measure(edit["replacement_text"])
        results[edit["finding_id"]] = {
            "method": "clause-markers/v1", "before": before, "after": after,
            "added_clauses": (new - old).total(), "removed_clauses": (old - new).total(),
            "added_references": sorted(references - existing),
            "removed_references": sorted(existing - references),
        }
    return results


def deltas(results):
    """The assessor already has both texts. Keep full counts and paths in the ledger."""
    changes = {}
    for key, result in results.items():
        changes[key] = {name: count - result["before"][name] for name, count in result["after"].items()}
        changes[key]["added_references"] = len(result["added_references"])
    return changes
