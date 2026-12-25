"""Check packet content, independent of generated prose or defect labels."""
import tempfile
import unittest
from pathlib import Path

from nlp_refinement import investigation as inv, reviewer_evidence
from nlp_refinement.codex_exec import canonical, digest


class InterfaceCoverage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def packet(self, texts, budget=100000):
        packet = dict(instructions="")
        inputs = {str(i): dict(artifact_relative_path=f"{i}/AGENTS.md", artifact_model_view=text,
                                verification_scope=dict(project=True, sources=[])) for i, text in enumerate(texts)}
        info = reviewer_evidence.attach(self.root, inputs, packet, budget)
        docs = packet.get("project_evidence", [])
        self.assertLessEqual(info["queries"], inv.MAX_QUERIES)
        self.assertLessEqual(len(docs), inv.MAX_EXCERPTS)
        self.assertLessEqual(sum(len(d["text"]) for d in docs), inv.MAX_CHARS)
        self.assertLessEqual(len(canonical(packet)), budget)
        for d in docs:
            raw = (self.root / d["relative_path"]).read_bytes()
            self.assertEqual(digest(raw), d["snapshot_hash"])
            self.assertEqual(d["text"], "\n".join(raw.decode().split("\n")[d["first_line"]-1:d["last_line"]]))
            self.assertLessEqual(len(d["text"]), inv.MAX_EXCERPT_CHARS)
        for data in inputs.values():
            self.assertEqual(data.get("review_sources", []), info["sources"])
        return docs

    def test_consumer_survives_noisy_members_and_late_option(self):
        flags = ["--slot-" + str(i) for i in range(24)]
        source = "\n".join(f"p.add_argument('{flag}')" for flag in flags)
        source += "\n" * 80 + "def route(opts):\n    if opts.slot_23:\n        return choices()"
        (self.root / "process.py").write_text(source)
        (self.root / "archive").mkdir()
        (self.root / "archive/process.py").write_text(source.replace('choices()', 'old()'))
        (self.root / "request.contract.md").write_text("Approved request")
        noise = [" ".join(f"`clue{i}_{j}`" for j in range(10)) for i in range(4)]
        for order in (flags, flags[::-1]):
            docs = self.packet([*noise, ' '.join(order), 'Read `./request.contract.md`'])
            self.assertTrue(any(d['relative_path']=='process.py' and 'return choices()' in d['text'] for d in docs))
            self.assertTrue(any('Approved request' in d['text'] for d in docs))

    def test_private_and_unavailable_sources_never_admitted(self):
        for name in ('password.py', '.hidden.py', 'visible.py'):
            (self.root / name).write_text("def run(opts):\n    return opts.white_space # --white-space")
        (self.root / 'link.py').symlink_to(self.root / 'visible.py')
        docs = self.packet(["--white-space"])
        self.assertEqual({doc['relative_path'] for doc in docs}, {'visible.py'})
        self.assertEqual([], self.packet(["--white-space"], 64))


class OptionFlow(unittest.TestCase):
    def test_definitions_and_calls_displace_unrelated_same_name_fields(self):
        for reverse in (True, False):
            with self.subTest(reverse=reverse), tempfile.TemporaryDirectory() as tmp:
                parts = ['def leaf(opts):\n    return accept(opts.destination)',
                         'def invoke(opts):\n    if opts.destination:\n        return leaf(opts)']
                if reverse:
                    parts.reverse()
                noise = [f'def unrelated_{i}(meta):\n    return meta.destination' for i in range(10)]
                lines = ('\n' * 45).join(["p.add_argument('--destination')", *noise, *parts, *noise])
                (Path(tmp) / 'app.py').write_text(lines)
                search = inv.ProjectEvidence(Path(tmp), set())
                hits = list(search.search(dict(kind='producer', symbol='destination', option='--destination')))
                self.assertLessEqual(len(hits), 4)
                for needle in ("--destination", "return leaf(opts)", "return accept(opts.destination)"):
                    self.assertTrue(any(needle in d['text'] for d in hits), needle)
                self.assertIn("per-query", search.limits)

    def test_adjacent_flags_share_one_exact_declaration_excerpt(self):
        with tempfile.TemporaryDirectory() as tmp:
            body = "pass\n" * 30 + "p.add_argument('--expose')\np.add_argument('--hide')\n" + "pass\n" * 30
            (Path(tmp) / 'app.py').write_text(body)
            search = inv.ProjectEvidence(Path(tmp), set())
            docs = {}
            requests = [dict(kind='producer', symbol=k, option='--'+k) for k in ('expose', 'hide')]
            search.collect_initial(requests, docs, [])
            self.assertEqual(len(docs), 1)
            item = docs['project0']
            self.assertEqual(item['text'], '\n'.join(body.split('\n')[item['first_line']-1:item['last_line']]))
            self.assertEqual(search.chars, len(item['text']))
