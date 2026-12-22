from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from nlp_refinement import codex_exec as cli, reviewer_evidence as reviewer, investigation


class ReviewerPaths(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def put(self, path, body="root field: message"):
        dest = self.root/path
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_text(body)

    def lookup(self, text, limit=100000):
        packet = {'instructions': 'read only'}
        data = dict(artifact_relative_path='AGENTS.md', artifact_model_view=text,
                    verification_scope=dict(project=True, sources=[]))
        facts = reviewer.attach(self.root, {'owner': data}, packet, limit)
        self.assertLessEqual(len(cli.canonical(packet)), limit)
        self.assertEqual(facts['sources'], data.get('review_sources', []))
        for doc in packet.get('project_evidence', []):
            self.assertEqual(doc['snapshot_hash'], cli.digest((self.root/doc['relative_path']).read_bytes()))
        self.assertTrue(all('text' not in d for d in facts['sources']))
        return [d['relative_path'] for d in facts['sources']], facts

    def test_explicit_names_without_shared_symbols(self):
        self.put('contracts/reply.md')
        self.put('src/entry.py', 'pass')
        self.put('contracts/回复 格式.md')
        paths, facts = self.lookup('参考 reply.md 和 src/entry.py，见 `contracts/回复 格式.md`。')
        self.assertEqual(paths, ['contracts/reply.md', 'src/entry.py', 'contracts/回复 格式.md'])
        self.assertEqual(facts['queries'], 3)

    def test_no_guessing_or_path_escape(self):
        for name in ('a/contracts/reply.md', 'b/contracts/reply.md', 'plain.md',
                     'secret.contract.md', '.hidden.contract.md', 'tests/handler.py'):
            self.put(name)
        (self.root/'alias.contract.md').symlink_to(self.root/'plain.md')
        self.assertEqual(self.lookup('reply.md plain.md ../a/contracts/reply.md /a/contracts/reply.md '
                         'old-a/contracts/reply.md secret.contract.md .hidden.contract.md '
                         'alias.contract.md tests/handler.py https://a/contracts/reply.md')[0], [])
        self.assertEqual(self.lookup('按 ./a/contracts/reply.md 执行')[0], ['a/contracts/reply.md'])

    def test_no_double_count_or_repeated_excerpt(self):
        self.put('reply.contract.md', 'use report_roles')
        paths, _ = self.lookup('reply.contract.md reply.contract.md report_roles')
        self.assertEqual(paths, ['reply.contract.md'])

    def test_bounded_and_no_leaf_guess_when_index_truncated(self):
        for i in range(17):
            self.put(f'contracts/c{i}.md')
        paths, facts = self.lookup(' '.join(f'c{i}.md' for i in range(17)))
        self.assertEqual(len(paths), 16)
        self.assertTrue(facts['limited'])
        self.assertEqual(facts['queries'], 16)
        with patch.object(investigation, 'MAX_FILES', 1):
            self.assertEqual(self.lookup('c0.md')[0], [])
            self.assertEqual(self.lookup('contracts/c0.md')[0], ['contracts/c0.md'])
        paths, facts = self.lookup('c0.md', 100)
        self.assertEqual(paths, [])
        self.assertTrue(facts['limited'])

    def test_large_file_can_still_supply_symbol_excerpt(self):
        self.put('reply.contract.md', 'report_roles\n' + 'data\n'*1500)
        paths, facts = self.lookup('reply.contract.md')
        self.assertEqual(paths, [])
        self.assertTrue(facts['limited'])
        self.assertEqual(self.lookup('reply.contract.md report_roles')[0], ['reply.contract.md'])
