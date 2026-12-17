"""Run the real CLI on isolated files; substitute only the Codex transport."""
from pathlib import Path
import json
import unittest
import test_batch_workflow as batch
from nlp_refinement import codex_exec, diagnosis

TEXT='主清单与备份清单不同。只能展示主清单。只能展示备份清单。禁止删除。'
CLAIM='规则允许不展示任何清单。'
CLEAN='必须展示主清单。禁止展示备份清单。'
NEW=dict(type='contradiction', statement='两条排他展示要求冲突。',quote=TEXT,
         relation='原候选核对展示要求时发现两条互斥规则。',consequence='展示的链接不同。',
         countercheck='未指定优先级。',recommendation='明确使用的清单。',severity='P2')
GAP=dict(type='contract',owner='清单维护者',need='两份清单的生效条件',impact='核对适用范围',
         basis_document='target',basis_quote='主清单与备份清单不同。',limitation_document='',limitation_quote='')
RECHECK=dict(quote=TEXT,result='排除不展示后，核对同一展示规则。')

class Cases(unittest.TestCase):
    guide_dir=batch.BatchTests.guide_dir
    setUp=batch.BatchTests.setUp
    cli=batch.BatchTests.cli
    turn=batch.BatchTests.turn

    def prepare(self, *, verdict='contradicted',quality='accurate',discoveries=(),gaps=(),
                review=None, block=False, text=TEXT, observed=False):
        self.root=self.root/'first'
        (self.root/'AGENTS.md').write_text(text)
        self.versions=[]
        def reviewer(role,rows):
            if role=='reviewer':
                rows[0]['result']['findings'][0]['statement']=CLAIM
        self.before_return=reviewer
        base=self.turn
        def transport(prompt, **kwargs):
            p=json.loads(prompt)
            final=base(prompt,**kwargs)
            if p['role']!='defect-verifier':
                return final
            self.versions.append(p['version'])
            obj=json.loads(final.output)
            items=obj['items']
            if p['version']=='causal-check/v1':
                if quality!='accurate' and verdict=='supported':
                    self.assertNotIn('0',p['items'])
                for k,c in p['items'].items():
                    self.assertFalse({'quality','recheck','relation','verdict','reason'} & c.keys())
                    if k=='0' and verdict=='contradicted':
                        items[k]['consequence']['state']='blocked'
                        items[k]['expectation']['state']='unknown'
                    if block and k!='0':
                        items[k]['consequence']['state']='unknown'
            else:
                r=items['0']
                r.update(verdict=verdict,quality=quality,clarification='' if quality=='accurate' else '核对指代',
                         discoveries=list(discoveries),gaps=list(gaps),reason='按当前候选核验')
                if verdict=='contradicted':
                    r.update(consequence='contradicted',target='none')
                    r['citations'][0]['use']='counterevidence'
                if verdict=='unresolved':
                    r.update(consequence='unknown',target='unknown')
                if observed:
                    r.update(kind='observed',reachability='unknown')
                if review is not None:
                    r['recheck']=review
                if 'investigation' in p:
                    r['requests']=[]
            return codex_exec.Final(final.thread,json.dumps(obj).encode())
        self.turn=transport

    def test_accurate_excluded_recover_with_single_shared_audit(self):
        self.prepare(discoveries=[NEW,NEW],review=RECHECK)
        x=self.cli('start')
        self.assertEqual(self.versions,['defect/v1','causal-check/v1'])
        self.assertEqual(x['defect_counts'],{'contradicted':1,'supported':1})
        self.assertEqual(x['review_counts']['proposals'],1)
        self.assertEqual(x['artifact_summaries'][0]['findings'][0]['statement'],NEW['statement'])
        a,b=x['artifact_summaries'][0]['defect_checks']['checks']
        self.assertEqual(b['recovered_from'],a['candidate_fingerprint'])
        self.assertEqual(a['related_fingerprints'],[b['candidate_fingerprint']])
        self.assertEqual(a['recheck_status'],'confirmed')
        self.assertIn(NEW['relation'],Path(x['reports']['review']['path']).read_text())
        self.assertEqual((self.root/'AGENTS.md').read_text(),TEXT)

    def test_accurate_excluded_clean_and_history(self):
        self.prepare(text=CLEAN, review=dict(quote=CLEAN,result='未发现与当前候选有关的其他问题'))
        x=self.cli('start','--verify-project')
        self.assertEqual(self.versions,['defect/v2','causal-check/v1'])
        self.assertEqual(x['candidate_rechecks'][0]['status'],'no-related-finding')
        self.assertEqual(x['pending_verification'],[])
        self.assertEqual(x['report_roles'],['review'])
        self.assertIn('未发现相关缺陷',Path(x['reports']['review']['path']).read_text())
        history=self.cli('status',x['batch_id'])['batches'][0]
        self.assertEqual(history['candidate_rechecks'],x['candidate_rechecks'])

    def test_accurate_excluded_evidence(self):
        self.prepare(review=RECHECK,gaps=[GAP])
        x=self.cli('start')
        self.assertEqual(x['candidate_rechecks'][0]['status'],'evidence-needed')
        self.assertIn(GAP['basis_quote'],x['evidence_requests'][0]['request'])
        self.assertNotIn('程序改进建议',x['evidence_requests'][0]['request'])

    def test_ambiguous_related_issue_replaces_internal_task(self):
        self.prepare(quality='ambiguous',verdict='unresolved',review=RECHECK,discoveries=[NEW])
        x=self.cli('start')
        self.assertEqual(x['pending_verification'],[])
        self.assertEqual(x['candidate_rechecks'][0]['status'],'confirmed')
        self.assertEqual(x['review_counts']['proposals'],1)
        self.assertEqual(self.versions,['defect/v1','causal-check/v1'])

    def test_recheck_for_accurate_unresolved_policy(self):
        self.prepare(verdict='unresolved',gaps=[GAP],review=RECHECK)
        x=self.cli('start')
        self.assertEqual(x['candidate_rechecks'][0]['status'],'evidence-needed')
        self.assertEqual(x['pending_verification'][0]['need_type'],'external-evidence')
        self.assertEqual(self.versions,['defect/v1'])

    def test_accurate_supported_no_new_search(self):
        self.prepare(verdict='supported')
        x=self.cli('start')
        self.assertNotIn('candidate_rechecks',x)
        self.assertEqual(x['review_counts']['proposals'],1)
        self.assertEqual(self.versions,['defect/v1','causal-check/v1'])

    def test_internal_ambiguity_not_user_task(self):
        self.prepare(quality='ambiguous',verdict='unresolved',review=RECHECK)
        x=self.cli('start')
        self.assertEqual(x['pending_verification'],[])
        self.assertEqual(x['candidate_rechecks'][0]['status'],'no-related-finding')
        self.assertEqual(self.versions,['defect/v1'])

    def test_local_end_does_not_resolve_missing_incident_receipts(self):
        self.prepare(quality='incomplete',verdict='unresolved',review=RECHECK,observed=True)
        x=self.cli('start')
        self.assertEqual(x['candidate_rechecks'][0]['status'],'verification-pending')
        self.assertEqual(x['pending_verification'][0]['need_type'],'verification')
        self.assertNotIn('evidence_requests',x)

    def test_blind_failure_not_a_clean_result(self):
        self.prepare(discoveries=[NEW],review=RECHECK,block=True)
        x=self.cli('start')
        self.assertEqual(x['candidate_rechecks'][0]['status'],'verification-pending')
        self.assertEqual(x['report_roles'],['review'])

    def reject(self,**kw):
        self.prepare(**kw)
        x=self.cli('start',expected=2)
        self.assertEqual(x['diagnostic'],'invalid-candidate-diagnosis')
        self.assertEqual(self.versions,['defect/v1'])
        self.assertEqual(x['review_counts']['reviewed_files'],0)

    def test_missing_recheck(self):
        self.reject()

    def test_fake_recheck(self):
        self.reject(review=dict(RECHECK,quote='伪造'))

    def test_no_link(self):
        self.reject(review=RECHECK,discoveries=[dict(NEW,relation='')])

    def test_no_gap_basis(self):
        self.reject(review=RECHECK,gaps=[dict(GAP,basis_quote='原文未提到的制度')])

    def test_no_unsolicited_discovery(self):
        self.reject(verdict='supported',discoveries=[NEW])

    def test_supported_but_ambiguous_is_history_only(self):
        self.prepare(quality='ambiguous',verdict='supported',review=RECHECK)
        x=self.cli('start')
        self.assertEqual(x['review_counts']['proposals'],0)
        self.assertEqual(x['candidate_rechecks'][0]['status'],'no-related-finding')
        self.assertNotIn('supported',x['defect_counts'])
        check,=x['artifact_summaries'][0]['defect_checks']['checks']
        self.assertEqual(check['judgment']['verdict'],'supported')
        self.assertTrue(check['history_only'])
        self.assertIn('原候选仅留档',Path(x['reports']['review']['path']).read_text())

    def test_same_claim_new_identity_and_history(self):
        self.prepare(quality='incomplete',verdict='supported',review=RECHECK,
                     discoveries=[dict(NEW,statement=CLAIM)])
        x=self.cli('start','--verify-project')
        old,new=x['artifact_summaries'][0]['defect_checks']['checks']
        self.assertNotEqual(old['candidate_fingerprint'],new['candidate_fingerprint'])
        self.assertEqual(new['recovered_from'],old['candidate_fingerprint'])
        self.assertEqual(x['review_counts']['proposals'],1)
        self.assertEqual(x['defect_counts'].get('supported'),1)
        self.assertEqual(x['candidate_rechecks'][0]['related_fingerprints'],[new['candidate_fingerprint']])
        self.assertEqual(self.cli('status',x['batch_id'])['batches'][0]['candidate_rechecks'],x['candidate_rechecks'])

    def test_same_issue_blocked_never_restores_original(self):
        self.prepare(quality='mixed',verdict='supported',review=RECHECK,discoveries=[NEW],block=True)
        x=self.cli('start')
        self.assertEqual(x['review_counts']['proposals'],0)
        self.assertEqual(x['candidate_rechecks'][0]['status'],'verification-pending')

    def test_accurate_improvement_can_recover(self):
        self.prepare(verdict='improvement',review=RECHECK,discoveries=[NEW])
        x=self.cli('start')
        self.assertEqual(x['artifact_summaries'][0]['findings'][0]['statement'],NEW['statement'])

    def test_accurate_unresolved_requires_review(self):
        self.reject(verdict='unresolved')

    def test_no_source_no_conditional_proposal(self):
        new=dict(NEW,type='conditional',protection='absent',
                 citations=[dict(document='target',quote=TEXT,use=k) for k in
                            ('expectation','path','trigger','consequence')])
        self.prepare(quality='incomplete',verdict='supported',review=RECHECK,discoveries=[new])
        x=self.cli('start')
        self.assertEqual(x['review_counts']['proposals'],0)
        self.assertEqual(x['candidate_rechecks'][0]['status'],'verification-pending')
        self.assertEqual(self.versions,['defect/v1'])

    def test_forged_conditional_quote_rejects_phase(self):
        new=dict(NEW,type='conditional',protection='absent',
                 citations=[dict(document='target',quote='伪造',use='expectation')])
        self.prepare(quality='incomplete',verdict='supported',review=RECHECK,discoveries=[new])
        x=self.cli('start','--verify-project',expected=2)
        self.assertEqual(x['diagnostic'],'defect-quote-not-in-snapshot')
        self.assertEqual(x['review_counts']['reviewed_files'],0)
        self.assertEqual(self.versions,['defect/v2'])

if __name__=='__main__':
    unittest.main()
