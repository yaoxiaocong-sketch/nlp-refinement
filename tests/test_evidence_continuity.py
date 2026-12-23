"""Coverage, prioritization and proof continuity across the actual CLI stages."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_v12_workflow as workflow
from nlp_refinement import investigation as inv, defect_verification as dv, codex_exec


class OptionLookup(unittest.TestCase):
    def test_request_failure_reports_only_structure(self):
        candidate = dict(statement="known", evidence="")
        good = dict(kind="producer", symbol="known", question="check")
        for change, reason in [({"symbol": "invented"}, "symbol-unbound"),
                               ({"symbol": "../outside"}, "symbol-format"),
                               ({"question": " "}, "question"), ({"question": "a"*501}, "question"),
                               ({"kind": "other"}, "kind"), ({"extra": "value"}, "fields")]:
            with self.subTest(reason=reason), self.assertRaises(codex_exec.TurnError) as error:
                inv.requests_for(dict(requests=[good, dict(good, **change)]), candidate, {})
            self.assertEqual(error.exception.detail, dict(request_index=1, request_error=reason))


    def test_named_source_without_flag_or_self_reference(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "bin").mkdir()
            (root / "mirror").mkdir()
            for i in range(18):
                (root / f"a{i}.py").write_text("import run_tool")
            (root / "mirror/run_tool.py").write_text("unrelated")
            body = "pass\n" * 1450 + "require_input()"
            (root / "bin/run_tool.py").write_text(body)
            candidate = dict(statement="Check invocation", evidence="Use bin/run_tool.py")
            for excluded in (set(), {"bin/run_tool.py"}):
                search = inv.ProjectEvidence(root, excluded)
                docs = {}
                search.collect_initial(inv.initial_queries([candidate], docs, set()), docs, [])
                self.assertNotIn("mirror/run_tool.py", [d["relative_path"] for d in docs.values()])
                selected = [d for d in docs.values() if d["relative_path"] == "bin/run_tool.py"]
                if excluded:
                    self.assertFalse(selected)
                    continue
                self.assertEqual(docs["project0"]["relative_path"], "bin/run_tool.py")
                self.assertTrue(any("require_input()" in d["text"] for d in selected))
                for d in selected:
                    self.assertLessEqual(len(d["text"]), inv.MAX_EXCERPT_CHARS)
                    self.assertEqual(d["snapshot_hash"], hashlib.sha256(body.encode()).hexdigest())
                    self.assertEqual(d["text"], "\n".join(body.split("\n")[d["first_line"]-1:d["last_line"]]))

    def test_named_file_and_caller_outrank_unrelated_identical_symbols(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for i in range(8):
                (root / f"a{i}.py").write_text("bind('--mode')\nrun()")
            (root / "z.py").write_text("bind('--mode')" + "\n" * 14 + "run()")
            search = inv.ProjectEvidence(root, set())
            docs, log = {}, []
            candidate = dict(statement="Check z.py --mode", evidence="")
            search.collect_initial(inv.initial_queries([candidate], docs, set()), docs, log)
            self.assertEqual(docs["project0"]["relative_path"], "z.py")
            self.assertIn("run()", docs["project0"]["text"])
            self.assertNotIn("hint", log[0])
            search = inv.ProjectEvidence(root, set())
            callers = search.search(dict(kind="callers", symbol="run", question="请检查 z.py 的调用"))
            self.assertEqual(next(callers)["relative_path"], "z.py")

    def test_only_grounded_mixed_replacements_without_open_questions_skip_fallback(self):
        docs = {"target": dict(kind="artifact"), "impl": dict(kind="source")}
        citations = [dict(document="target", use="expectation")]
        citations.extend(dict(document="impl", use=use) for use in
                         ("path", "trigger", "consequence", "counterevidence"))
        answer = dict(verdict="unresolved", citations=citations)
        detail = dict(quality="mixed", discoveries=[{}], gaps=[])
        def check(requests=()):
            return dv.rechecked_without_gap(answer, detail, requests, dict(evidence="rule"), docs)
        self.assertTrue(check())
        self.assertFalse(check([{}]))
        for field, value in (("quality", "accurate"), ("gaps", [{}]), ("discoveries", [])):
            with patch.dict(detail, {field: value}):
                self.assertFalse(check())
        with patch.dict(answer, verdict="supported"):
            self.assertFalse(check())
        citations.pop()
        self.assertFalse(check())

    def test_related_source_keeps_provenance_without_parent_verdict(self):
        doc = dict(kind="source", text="one\ntwo", relative_path="api.py", snapshot_hash="a")
        parent = dict(verdict="unresolved", citations=[dict(document="impl", quote="one")])
        result = dv.evidence_for_handoff(dict(citations=[]), {}, {"impl": doc}, [parent, parent])
        self.assertEqual(result["related_source_context"], parent["citations"])
        self.assertNotIn("unresolved", json.dumps(result))
        self.assertNotIn("text", result["sources"]["impl"])

    def test_fresh_verifier_leads_precede_deferred_broad_hits(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            def request(i):
                return dict(kind="producer", symbol=f"method_{i}")
            for i in range(20):
                (root / f"s{i}.py").write_text(f"def method_{i}(): pass")
            search = inv.ProjectEvidence(root, set())
            docs = {}
            search.collect_initial(map(request, range(18)), docs, [])
            self.assertEqual(len(docs), 12)
            search.collect([request(19)], docs, [])
            self.assertEqual(docs["project12"]["relative_path"], "s19.py")
            search.collect(search.deferred, docs, [])
            self.assertEqual(len(docs), 16)
            self.assertEqual(search.limits, {"queries"})

    def test_deferred_excerpts_are_available_once_without_repeating_queries(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for i in range(4):
                (root / f"s{i}.py").write_text("one()\ntwo()\nthree()\nfour()".replace("\n", "\n" * 60))
            search = inv.ProjectEvidence(root, set())
            docs = {}
            search.collect_initial([dict(kind="producer", symbol=name)
                                    for name in ("one", "two", "three", "four")], docs, [])
            self.assertEqual(len(docs), 12)
            search.collect(search.deferred * 2, docs, [])
            self.assertEqual(len(docs), 16)
            self.assertEqual(len(search.tried), 4)
            self.assertEqual(search.chars, sum(len(doc["text"]) for doc in docs.values()))

    def test_literal_and_consumer_precede_broad_hits_across_whole_index(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for i in range(70):
                (root / f"a{i}.py").write_text("print(output_mode)")
            (root / "z.py").write_text("register('--output-mode')\n" + "\n" * 80 +
                                       "if inputs.output_mode:\n    validate(inputs.output_mode)\n")
            (root / "credentials.py").write_text("register('--output-mode')")
            search = inv.ProjectEvidence(root, set())
            docs = {}
            search.collect(inv.initial_queries([dict(statement="使用 --output-mode。", evidence="")],
                                               docs, search.definitions), docs, [])
            self.assertEqual({x["relative_path"] for x in docs.values()}, {"z.py"})
            self.assertEqual(len(docs), 2)
            self.assertTrue(any("validate(" in x["text"] for x in docs.values()))
            self.assertFalse(search.limited)

    def test_multi_option_fairness_and_specific_budget_reason(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(inv, "MAX_EXCERPTS", 2):
            root = Path(folder)
            for i in range(5):
                (root / f"s{i}.ts").write_text("bind('--first')\n" + "\n" * 50 + "bind('--second')")
            search = inv.ProjectEvidence(root, set())
            docs = {}
            search.collect(inv.initial_queries([dict(statement="--first --second", evidence="")], docs, set()),
                           docs, [])
            self.assertEqual({x["text"].strip() for x in docs.values()}, {"bind('--first')", "bind('--second')"})
            self.assertEqual(search.limits, {"per-query", "excerpts"})

    def test_reject_unbound_proof_before_forwarding(self):
        with self.assertRaisesRegex(codex_exec.TurnError, "invalid-causal-quote"):
            dv.evidence_for_handoff(dict(citations=[]), {"path": dict(document="p", quote="missing")},
                                    {"p": dict(kind="source", text="safe")})


class ProofHandoff(unittest.TestCase):
    setUp = workflow.Workflow.setUp
    cli = workflow.Workflow.cli
    guide_dir = workflow.Workflow.guide_dir
    native_verifier = True
    prepare = workflow.Workflow.prepare
    shared = workflow.Workflow.shared

    def test_recovered_claim_passes_independently_quoted_code_to_both_stages(self):
        self.shared(["same", "necessary"])
        with (self.root / "AGENTS.md").open("a") as target:
            target.write("\nUse --target-file.\n")
        source = "register('--target-file')\nvalidate(inputs.target_file)\n"
        (self.root / "command.py").write_text(source)
        snapshot = hashlib.sha256(source.encode()).hexdigest()
        generate, answer = self.before_return, self.modify
        captured = []
        def candidates(role, rows):
            generate(role, rows)
            if role == "reviewer":
                for f in rows[0]["result"]["findings"]:
                    f["statement"] += " --target-file"
        def verify(blind, key, item, row):
            if blind and key == "2":
                row["consequence"].update(document="project1", first=2, count=1)
                row["relation_checks"] = {
                    str(i): dict(original_question="义务", new_question="义务", test="相同", decision="same")
                    for i in range(2)}
            else:
                answer(blind, key, item, row)
                if not blind:
                    row["citations"].append(dict(anchor="d1L1", count=1, use="counterevidence"))
        def turn(prompt, **kw):
            packet = json.loads(prompt)
            role = packet["role"]
            captured.append(packet["version"] if role == "defect-verifier" else role)
            if role == "reviewer":
                doc, = packet["project_evidence"]
                self.assertEqual(doc["text"], source)
            elif role == "defect-verifier":
                doc = packet["documents"]["project1"]
                self.assertCountEqual(doc["lines"].values(), source.split("\n"))
            else:
                doc = packet["items"][0]["validated_findings"][0]["defect_verification"]["sources"]["project1"]
            self.assertEqual(doc["snapshot_hash"], snapshot, role)
            self.assertEqual(doc["relative_path"], "command.py", role)
            self.assertEqual(doc["kind"], "source", role)
            if packet["role"] in ("proposer", "proposal-assessor"):
                found, = packet["items"][0]["validated_findings"]
                verified = found["defect_verification"]
                self.assertEqual(verified["independent_citations"], [
                    dict(document="project1", quote="validate(inputs.target_file)", stage="consequence")])
                self.assertEqual(verified["related_source_context"], [
                    dict(document="project1", quote="register('--target-file')")])
                self.assertNotIn("text", verified["sources"]["project1"])
            return workflow.Workflow.turn(self, prompt, **kw)
        self.before_return, self.modify, self.turn = candidates, verify, turn
        view = self.cli("start")
        self.assertEqual(captured, ["reviewer", "defect/v2", "causal-check/v1", "proposer", "proposal-assessor"])
        self.assertIn("已索引", Path(view["reports"]["review"]["path"]).read_text())


class ConcurrentChecks(unittest.TestCase):
    def test_worker_overlap_and_no_later_dispatch_after_rejection(self):
        import threading
        from nlp_refinement import batch_workflow as batch
        jobs = {str(k): ({"findings": [k]}, {}, {}) for k in range(3)}
        barrier = threading.Barrier(2)
        seen, events, detail = [], [], {}
        def screen(store, root, batch_id, attempt, data, prepared, inputs, limit, progress):
            seen.append(data)
            progress("defect-verifier")
            barrier.wait(5)
            if data == "0":
                raise codex_exec.TurnError("invalid-causal-quote")
            # The second independent worker may finish, but cannot dispatch a new turn.
            import time
            deadline = time.monotonic() + 5
            while "run_id" in detail and time.monotonic() < deadline:
                time.sleep(0.01)
                progress("next")
        with patch.object(batch, "require_pending_revision"), patch.object(dv, "screen", screen):
            with self.assertRaisesRegex(codex_exec.TurnError, "invalid-causal-quote"):
                batch.verify_members(None, None, "", 1, {k:k for k in jobs}, jobs, 100, events.append, detail)
        self.assertCountEqual(seen, ["0","1"])
        self.assertEqual(detail["run_id"], "0")
        self.assertEqual(events.count("defect-verifier"), 2)

    def test_unrelated_clues_cannot_hide_late_source(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for i in range(70):
                (root / f"test_{i}.py").write_text("lookup_method()")
            (root / "z.py").write_text("def lookup_method(): pass")
            search = inv.ProjectEvidence(root, set())
            docs = list(search.search({"kind":"producer","symbol":"lookup_method"}))
            self.assertEqual(docs[0]["relative_path"], "z.py")
            self.assertEqual(len(docs), 4)
            self.assertEqual(search.limits, {"per-query"})
