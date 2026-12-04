"""Dedicated coordination history backed by the Core adapter's atomic Git publication."""
from store import _document, Snapshot, Store


class WorkStore(Store):
    follow_head = False
    ref = "refs/heads/gizmo-work-state"
    state_path = ".gizmo-core/work-state.json"

    def _load(self):
        revision, exists, state, receipts = super()._load()
        if exists:
            return revision, exists, state, receipts

        # Old pilot versions wrote jobs into the same ref as general capabilities.
        # Fork from their original tip so the receipt's original commit stays in
        # the first-parent chain, even after later work commits and client retries.
        legacy_ref = self._git("rev-parse", "--verify", Store.ref, check=False)
        if legacy_ref.returncode:
            return revision, None, state, receipts
        tip = legacy_ref.stdout.decode().strip()
        try:
            legacy = _document(self._blob(tip, Store.state_path), Store.state_path, tip)
        except FileNotFoundError:
            return revision, None, state, receipts
        jobs = legacy["data"].get("work_items", {})
        if not jobs:
            return revision, None, state, receipts
        imported = {}
        for key, record in legacy["receipts"].items():
            result = record["result"]
            work_id = result.get("work_id")
            if not isinstance(work_id, str) or work_id not in jobs:
                continue
            is_enqueue = key == "work/enqueue/" + work_id and set(result) == {"work_id", "status"}
            is_request = key.startswith("work/request/") and set(result) == {"work_id", "status", "attempt"}
            if is_enqueue or is_request:
                imported[key] = {**record, "legacy_core": True}
        return tip, None, Snapshot(self, tip, {"work_items": jobs}), imported

    def _receipt(self, key, record, tip, receipts=None):
        if record.get("legacy_core"):
            original = {k: v for k, v in record.items() if k != "legacy_core"}
            return Store(self.root)._receipt(key, original, tip)
        return super()._receipt(key, record, tip, receipts)
