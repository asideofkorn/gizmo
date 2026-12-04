"""Generic entity handles backed by frozen external references, for isolated evals.

No People vocabulary or source bodies are installed in Core. Entity registration
uses Core's independent revision; relationships use Evolution's claim revision.
"""
import copy
import importlib
import json
from pathlib import Path
from typing import Any

PREFIX = 'external:knowledge-source:'
READS = ('discover_graph', 'resolve_entity', 'identity_questions')
WRITES = ('capture_entity',)


def reference(binding):
    return PREFIX + json.dumps(binding, sort_keys=True, separators=(',', ':'))


def binding(reference):
    if not isinstance(reference, str) or not reference.startswith(PREFIX):
        raise ValueError('This graph accepts only frozen source bindings.')
    return json.loads(reference[len(PREFIX):])


class Graph:
    def __init__(self, engine, writable=False):
        core = importlib.import_module('core')
        store = importlib.import_module('store')
        runtime = Path(importlib.import_module('evolution').__file__).resolve().parent
        if Path(core.__file__).resolve().parent != runtime:
            raise ImportError('Core resolved outside the explicit runtime.')
        archive = engine.archive

        class GuardedStore(store.Store):
            def read(self):
                archive.assert_snapshot()
                revision, state = super().read()
                for entity in state.get('entities', {}).values():
                    archive.bindings([binding(ref) for ref in entity['sources']])
                return revision, state

            def _git(self, *args, **kwargs):
                if args and args[0] == 'update-ref':
                    archive.assert_snapshot()
                return super()._git(*args, **kwargs)

        self.core = core.Core(engine.store.root, writable=writable)
        self.core.store = GuardedStore(engine.store.root)
        self.archive, self.writable = archive, writable

    def discover_graph(self) -> dict[str, Any]:
        """Get entity-store revision. Use this revision for capture_entity only.

        Relationships are source-bound claims: subject=entity handle,
        value=target handle or a typed object containing target and role.
        Use discover_evolution's revision for capture_claim. No implicit merges.
        """
        revision, state = self.core.store.read()
        return {'revision': revision, 'capabilities': list(READS + (WRITES if self.writable else ())),
                'entity_count': len(state.get('entities', {})),
                'relationship_tools': ['query_domain', *(['capture_claim'] if self.writable else [])],
                'verification': 'agent_reported', 'seed_schema_required': False}

    def resolve_entity(self, query: str, kind: str | None = None) -> dict[str, Any]:
        """Find all plausible entity handles; matching a name does not prove identity."""
        if not isinstance(query, str) or not query.strip() or len(query)>300:
            raise ValueError('Use a nonempty query up to 300 characters.')
        entities=importlib.import_module('entity_domain')
        revision,state=self.core.store.read()
        result=entities.resolve(state,query,kind)
        active=entities.active(state)
        for row in result['candidates']:
            row['sources']=[binding(ref) for ref in active[row['entity_id']]['sources']]
            row['evidence']=self.archive.bindings(row['sources'])
            row['verification']='agent_reported'
        return {'revision':revision,**result}

    def identity_questions(self) -> dict[str, Any]:
        """Read unresolved identity questions without authority to merge people."""
        return self.core.identity_questions(status='all')

    def capture_entity(self, operation_id: str, label: str, sources: list[dict[str, str]],
                       expected_revision: str, kind: str | None = None,
                       aliases: list[str] | None = None, keys: list[str] | None = None) -> dict[str, Any]:
        """Register a source-bound handle. Reuse a resolved handle only with evidence.

        sources requires exact source_id/revision/locator bindings. Use opaque
        operation IDs and discover_graph's revision, not the claim-store revision.
        A same-name match remains an open question; this tool never merges.
        """
        self.archive.bindings(sources)
        if not isinstance(label, str) or not 1 <= len(label) <= 300:
            raise ValueError('Entity label must contain 1–300 characters.')
        if kind is not None and (not isinstance(kind, str) or len(kind) > 100):
            raise ValueError('Entity kind must be bounded text.')
        for values in (aliases, keys):
            if values is not None and (not isinstance(values, list) or len(values) > 16 or
                    any(not isinstance(v, str) or not 1 <= len(v) <= 300 for v in values)):
                raise ValueError('Use at most 16 bounded aliases/keys.')
        _,state=self.core.store.read()
        entities=state.get('entities',{})
        minted=importlib.import_module('entity_domain').mint(operation_id)
        if minted not in entities and len(entities)>=256:
            raise ValueError('Experiment entity budget exceeded (256).')
        return self.core.capture_entity(operation_id, label, [reference(s) for s in sources],
                                        expected_revision, kind=kind, aliases=aliases, keys=keys)

    def snapshot(self):
        """Coordinator-only canonical graph signature; excludes receipt timestamps."""
        _, state = self.core.store.read()
        return [{k: copy.deepcopy(v) for k, v in row.items() if k != 'created_revision'}
                for _, row in sorted(state.get('entities', {}).items())]
