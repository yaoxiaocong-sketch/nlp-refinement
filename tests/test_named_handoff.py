import hashlib
from pathlib import Path
import tempfile
import unittest

from nlp_refinement import investigation, reviewer_evidence


class NamedHandoff(unittest.TestCase):
    def test_named_contract_survives_no_shared_symbols(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for path in ['contracts/8-alpha.v3.json', 'mirror/contracts/8-alpha.v3.json']:
                (root/path).parent.mkdir(parents=True)
                (root/path).write_text('{"enum":[17, 19]}')
            target = '遵循 `contracts/8-alpha.v3.json`。只发数字 42。'
            inputs = {'x': dict(artifact_model_view=target, artifact_relative_path='AGENTS.md',
                                verification_scope=dict(project=True, sources=[]))}
            packet = dict(instructions='')
            reviewer_evidence.attach(root, inputs, packet, 40000)
            source, = packet['project_evidence']
            self.assertEqual(source['relative_path'], 'contracts/8-alpha.v3.json')
            for quote in [target, '只发数字 42。']:
                docs = {'target': dict(kind='artifact', text=target)}
                search = investigation.ProjectEvidence(root, set())
                candidate = dict(statement='数值不符合约束', evidence=quote)
                search.collect_initial(investigation.initial_queries([candidate], docs, search), docs, [])
                found = [v for v in docs.values() if v.get('kind') == 'contract']
                self.assertEqual([source], found)
                self.assertEqual(source['snapshot_hash'], hashlib.sha256(source['text'].encode()).hexdigest())

    def test_alias_is_only_resolved_when_unique_and_index_complete(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for parent in ('contracts', 'api'):
                (root/parent).mkdir()
                (root/parent/'rules.json').write_text('{}')
            index = investigation.ProjectEvidence(root, set())
            _, resolve = investigation.named_index(index)
            self.assertEqual(list(resolve('rules.json')), [])
            self.assertEqual(list(resolve('`../api/rules.json`')), [])
            self.assertEqual(list(resolve('`./contracts/rules.json`')), ['contracts/rules.json'])
            (root/'api/rules.json').unlink()
            index = investigation.ProjectEvidence(root, set())
            _, resolve = investigation.named_index(index)
            self.assertEqual(list(resolve('rules.json')), ['contracts/rules.json'])
            index.mark_limit('files')
            _, resolve = investigation.named_index(index)
            self.assertEqual(list(resolve('rules.json')), [])
            self.assertEqual(list(resolve('contracts/rules.json')), ['contracts/rules.json'])
