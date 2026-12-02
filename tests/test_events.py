from decimal import Decimal

from massmatch.mass_editions.service import head
from massmatch.certificate_events.fold import fold
from massmatch.primitives import Problem
from tests import Workspace


class TestLiveSignals(Workspace):
    def signal(self,kind,values=None,**changes):
        return {'event':'input-1','target':'desk-a','revision':1,'kind':kind,'at':self.at+10,
                'data':{} if values is None else values,**changes}

    def state(self,at,enforce=None):
        with self.desk.store.transaction() as tx:
            return fold(tx,head(tx),at,at if enforce is None else enforce)

    def test_future_reading_cannot_reach_earlier_lookup(self):
        # TRAP-42: the observable feature view must exclude future data.
        self.install_catalog()
        self.desk.update(self.signal('reading',{'schema':'probe','quantity':99}))
        self.assertEqual(self.state(self.at).states,{})
        reading=self.state(self.at+10).states['desk-a'].reading
        self.assertEqual(reading['quantity'],99)
        self.assertEqual(reading['observed_at'],self.at+10)

    def test_rollback_snapshot_enforces_later_permission_change(self):
        self.install_catalog()
        self.desk.update(self.signal('access',{'roles':['reviewer']}))
        evidence=self.state(self.at,enforce=self.at+120)
        self.assertEqual(evidence.states['desk-a'].audience,('reviewer',))
        self.assertEqual(evidence.sequence,1)

    def test_event_is_idempotent_and_detects_reuse(self):
        self.install_catalog()
        first=self.signal('block')
        self.assertEqual(self.desk.update(first),{'event':'input-1','sequence':1,'replayed':False})
        self.assertEqual(self.desk.update(first)['replayed'],True)
        with self.assertRaisesRegex(Problem,'EVENT_ID_CONFLICT'):
            self.desk.update({**first,'kind':'resume'})

    def test_stale_resume_cannot_undo_a_newer_block(self):
        self.install_catalog()
        self.desk.update(self.signal('block',at=self.at+100))
        with self.assertRaisesRegex(Problem,'STALE_RESUME'):
            self.desk.update(self.signal('resume',event='old-update',at=self.at+80))
        self.assertTrue(self.state(self.at+120).states['desk-a'].blocked)

    def test_observations_follow_entity_revisions(self):
        self.install_catalog()
        self.desk.update(self.signal('reading',{'schema':'probe'}))
        self.desk.stage(self.case['delta'])
        self.desk.release({'expected':1,'batch':self.case['delta']['batch']})
        self.assertNotIn('desk-a',self.state(self.at+250).states)
        with self.assertRaisesRegex(Problem,'STALE_EVENT_REVISION'):
            self.desk.update(self.signal('reading',{'schema':'probe'},event='old-probe'))

    def test_impossible_reservation_rejected(self):
        self.install_catalog()
        with self.assertRaisesRegex(Problem,'EMPTY_RESERVATION'):
            self.desk.update(self.signal('reservation',{'opens':self.at,'closes':self.at,'request':'queue'}))
        self.assertEqual(self.state(self.at+200).sequence,0)


class TestInspectionEvidence(Workspace):
    """TRAP-55..59: repeated inspection readings bound the certified error."""

    def reading(self, event, value, *, at=None, revision=1, **data):
        return {'event':event,'target':'desk-a','revision':revision,
                'kind':'reading','at':self.at if at is None else at,
                'data':{'schema':'probe','bias_mg':value['bias_mg'],
                        'uncertainty_mg':value['uncertainty_mg'],**data}}

    def lookup(self, at=None, request=None):
        message={**self.case['normal'],'at':self.at if at is None else at}
        if request is not None:
            message['request']=request
        return self.desk.lookup(message,self.reader)

    def test_single_outlier_does_not_evict_a_weight(self):
        self.install_catalog()
        self.desk.update(self.reading('probe-1',{'bias_mg':0.15,'uncertainty_mg':0.04}))
        result=self.lookup(at=self.at+60,request='outlier')
        rows={row['key']:row for row in result['rows']}
        self.assertIn('desk-a',rows)
        self.assertGreaterEqual(Decimal(rows['desk-a']['details']['tolerance_margin_mg']),0)

    def test_corroborated_drift_evicts_the_weight(self):
        self.install_catalog()
        for index,value in enumerate((0.22,0.23,0.24)):
            self.desk.update(self.reading(f'probe-{index}',{'bias_mg':value,'uncertainty_mg':0.04},
                                          at=self.at+10+index*10))
        result=self.desk.lookup({**self.case['normal'],'at':self.at+60,'request':'drift'},self.reader)
        self.assertNotIn('desk-a',{row['key'] for row in result['rows']})
        self.assertEqual(result['filters'].get('TOLERANCE_UNPROVEN'),1)

    def test_evidence_expires_and_stops_affecting_the_margin(self):
        self.install_catalog()
        fresh=self.reading('probe-1',{'bias_mg':0.15,'uncertainty_mg':0.04},at=self.at+10,
                           valid_until=self.at+200)
        self.desk.update(fresh)
        early=self.lookup(at=self.at+20,request='fresh-evidence')
        late=self.lookup(at=self.at+200,request='expired-evidence')
        early_row=next(row for row in early['rows'] if row['key']=='desk-a')
        late_row=next(row for row in late['rows'] if row['key']=='desk-a')
        self.assertGreater(early_row['details']['inspection_confidence'],
                           late_row['details']['inspection_confidence'])
        self.assertLess(Decimal(early_row['details']['tolerance_margin_mg']),
                        Decimal(late_row['details']['tolerance_margin_mg']))
        self.assertEqual(late_row['details']['inspection_readings'],0)
        self.assertEqual(Decimal(late_row['details']['upper_error_mg']),Decimal('0.12'))

    def test_readings_leave_the_shortlist_when_the_weight_is_deactivated(self):
        self.install_catalog()
        self.desk.update(self.reading('probe-1',{'bias_mg':0.15,'uncertainty_mg':0.04},at=self.at+10))
        self.desk.update({'event':'stop','target':'desk-a','revision':1,'kind':'block',
                          'at':self.at+40,'data':{}})
        result=self.desk.lookup({**self.case['normal'],'at':self.at+60,'request':'stopped'},self.reader)
        self.assertNotIn('desk-a',{row['key'] for row in result['rows']})

    def test_readings_bound_to_the_certificate_revision(self):
        self.install_catalog()
        self.desk.update(self.reading('probe-1',{'bias_mg':0.15,'uncertainty_mg':0.04},at=self.at+10))
        self.desk.stage(self.case['delta'])
        self.desk.release({'expected':1,'batch':self.case['delta']['batch']})
        before=self.desk.lookup({**self.case['normal'],'at':self.at+150,'request':'reissued'},self.reader)
        before_row=next(row for row in before['rows'] if row['key']=='desk-a')
        self.assertEqual(before_row['details']['inspection_readings'],0)
        self.assertEqual(Decimal(before_row['details']['upper_error_mg']),Decimal('0.12'))
        # A replacement reading against the new revision is usable again.
        self.desk.update({'event':'probe-2','target':'desk-a','revision':2,'kind':'reading',
                          'at':self.at+160,'data':{'schema':'probe','bias_mg':0.24,'uncertainty_mg':0.04}})
        refreshed=self.desk.lookup({**self.case['normal'],'at':self.at+200,'request':'after-probe'},self.reader)
        refreshed_row=next(row for row in refreshed['rows'] if row['key']=='desk-a')
        self.assertEqual(refreshed_row['details']['inspection_readings'],1)
        self.assertGreater(Decimal(refreshed_row['details']['upper_error_mg']),Decimal('0.12'))


    def test_resumed_weight_accepts_only_post_resume_readings(self):
        self.install_catalog()
        self.desk.update(self.reading('probe-before',{'bias_mg':0.30,'uncertainty_mg':0.04},at=self.at+10))
        self.desk.update({'event':'stop','target':'desk-a','revision':1,'kind':'block',
                          'at':self.at+20,'data':{}})
        self.desk.update({'event':'resume','target':'desk-a','revision':1,'kind':'resume',
                          'at':self.at+30,'data':{}})
        self.desk.update(self.reading('probe-after',{'bias_mg':0.15,'uncertainty_mg':0.04},at=self.at+40))
        result=self.desk.lookup({**self.case['normal'],'at':self.at+60,'request':'resumed'},self.reader)
        row=next(entry for entry in result['rows'] if entry['key']=='desk-a')
        self.assertEqual(row['details']['inspection_readings'],1)
        self.assertNotEqual(Decimal(row['details']['upper_error_mg']),Decimal('0.34'))
