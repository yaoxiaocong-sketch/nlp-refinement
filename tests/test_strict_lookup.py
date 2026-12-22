from pathlib import Path
import tempfile
import unittest
from nlp_refinement import reviewer_evidence as reviewer


class StrictLookup(unittest.TestCase):
    def lookup(self, files, text='调用 submit_job。'):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name,body in files.items():
                file = root/name
                file.parent.mkdir(exist_ok=True,parents=True)
                file.write_text(body)
            owner = dict(artifact_relative_path='AGENTS.md',artifact_model_view=text,
                         verification_scope=dict(project=True,sources=[]))
            packet = dict(instructions='Review')
            facts = reviewer.attach(root,{'one':owner},packet,100000)
            self.assertLessEqual(facts['queries'],16)
            self.assertEqual(facts['sources'],owner.get('review_sources',[]))
            return {doc['relative_path'] for doc in facts['sources']}

    def test_follow_bound_guard_but_not_third_hop(self):
        files = {'api.py':'from auth import check as allowed\ndef submit_job(): return allowed()',
                 'auth.py':'import policy as p\ndef check(): return p.verify()',
                 'policy.py':'from last import decide\ndef verify(): return decide()',
                 'last.py':'def decide(): return False','other.py':'def check(): return True'}
        self.assertEqual(self.lookup(files),{'api.py','auth.py','policy.py'})
        self.assertEqual(self.lookup(files,'在 api.py 调用 submit_job。'),{'api.py','auth.py','policy.py'})

    def test_relative_import_cycle_and_branch(self):
        files = {'pkg/api.py':'from .auth import check\nasync def submit_job(): return await check()',
                 'pkg/auth.py':'from .api import submit_job\nasync def check(): return await submit_job()',
                 'auth.py':'def check(): return True'}
        self.assertEqual(self.lookup(files),{'pkg/api.py','pkg/auth.py'})

    def test_shadow_and_unknown_bindings_are_not_links(self):
        for code in ('def submit_job(): return check()', 'def submit_job(check): return check()',
                     'from auth import check\ncheck = bypass\ndef submit_job(): return check()',
                     'from auth import check\ndef submit_job(check): return check()',
                     'from auth import check\ndef submit_job():\n    from other import check\n    return check()',
                     'from auth import check\ndef submit_job(): return globals()["check"]()',
                     'from auth import check\ndef submit_job():\n    def unused(): return check()\n    return True'):
            with self.subTest(code=code):
                self.assertEqual(self.lookup({'api.py':code,'auth.py':'def check(): return False'}),{'api.py'})

    def test_no_dynamic_execution_and_malformed_source_fallback(self):
        files = {'api.py':'raise SystemExit\nfrom auth import check\ndef submit_job(): return check()',
                 'auth.py':'def check(:\n    pass'}
        self.assertEqual(self.lookup(files),{'api.py'})
