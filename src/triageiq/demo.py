from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel

from .config import Catalog, Rules
from .events import Change, JiraIssue, normalize
from .store import Store


class Demo(BaseModel):
    issues: list[JiraIssue]
    changes: list[Change]


def load_demo(store: Store) -> int:
    data = Demo.model_validate_json(Path("fixtures/demo.json").read_bytes())
    store.set_mode("demo")
    store.load_changes(data.changes)
    return sum(store.ingest(normalize(i, store.catalog)) for i in sorted(
        data.issues, key=lambda i: (i.fields.updated, i.key)))


class ReplayLabels(BaseModel):
    original_pages: list[str]
    confirmed_criticals: list[str]


def replay(rules: Rules, catalog: Catalog) -> dict:
    labels = ReplayLabels.model_validate_json(Path("fixtures/replay-labels.json").read_bytes())
    with TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "replay.db", rules, catalog)
        load_demo(store)
        seen, paged = set(), set()
        pages_after = 0
        for cluster in store.clusters():
            detail = store.detail(cluster["id"])
            assert detail is not None
            keys = {m["key"] for m in detail["members"]}
            seen.update(keys)
            if detail["alerts"]:
                paged.update(keys)
                pages_after += len(detail["alerts"])
        if not (set(labels.original_pages) | set(labels.confirmed_criticals)) <= seen:
            raise ValueError("replay labels reference Jira issues absent from the demo")
        before = len(labels.original_pages)
        missed = sorted(set(labels.confirmed_criticals) - paged)
        return {"dataset": "synthetic-demo", "rule_version": rules.rule_version,
                "pages_before": before, "pages_after": pages_after,
                "reduction_pct": round(100 * (1-pages_after/before), 2) if before else None,
                "missed_critical": len(missed), "missed_keys": missed}
