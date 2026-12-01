"""Alfred by text, apply mode (Alfred rebuild v2, PR 4b): Wednesday's
CONFIRMED writes for a rep's leads, saved through the text's own checks and
write — no model call, Ventana keys only, exactly once per key, all or none.

    python3 manage.py test maps.test_alfred_apply
"""
import datetime as dt
import json
from unittest import mock

from django.test import Client, override_settings

from . import alfred_text
from .models import APIRateWindow, GHLWebhookLog, Lead, VoiceCallLog, WebhookConfig
from .test_alfred_text import APPOINTMENT, NOW, URL, AlfredTextBase
from .test_hub_integration import _ImmediateTimers

KEY = 'alfred-apply:0f8c2d6e-6a51-4c1e-9a43-5d1c2b7e9f10:3'
ASKED = NOW - dt.timedelta(minutes=20)
LEAD_FIELDS = ('disposition', 'sat', 'call_notes', 'follow_up_date', 'follow_up_time', 'monthly_cost', 'total_cost',
               'adders', 'post_appt_notes', 'call_transcript', 'appointment_datetime', 'rep_id', 'cancelled')


class ApplyBase(AlfredTextBase):
    def apply(self, leads, tenant=None, key=KEY, asked_at=ASKED, **body):
        spec = {'key': key, 'asked_at': asked_at.isoformat() if hasattr(asked_at, 'isoformat') else asked_at,
                'leads': leads}
        body = {'rep_id': self.v_rep.id, 'apply': spec, **body}
        return Client().post(URL, data=json.dumps(body), content_type='application/json',
                             HTTP_AUTHORIZATION=f'Bearer {(tenant or self.v_tenant).api_key}')

    def one(self, fields=None, lead=None, said='Vera sold, $180/mo, 2 zones', move=None):
        item = {'lead_id': (lead or self.lead).id, 'said': said, 'set': fields if fields is not None else {}}
        if move is not None:
            item['move'] = move
        return item

    def snapshot(self, lead):
        row = Lead.all_objects.get(pk=lead.pk)
        return {f: getattr(row, f) for f in LEAD_FIELDS}

    def texts(self):
        return VoiceCallLog.all_objects.filter(channel='text')

    def before_the_next_ask(self):
        """The call logs so far, dated an hour before NOW: the patched clock stamps created_at with NOW itself, so an
        earlier exchange would otherwise read as newer than the next apply's asked_at (NOW - 1 s)."""
        VoiceCallLog.all_objects.update(created_at=NOW - dt.timedelta(hours=1))


class ApplyTests(ApplyBase):
    SALE = {'disposition': 'sale', 'sat': True, 'total_cost': '$9,800', 'monthly_cost': '$180', 'zones': '2',
            'call_notes': 'Sold, two zones, financing approved'}

    def test_a_confirmed_sale_is_saved_as_a_text_saves_it(self):
        r = self.apply([self.one(dict(self.SALE))])
        self.assertEqual(r.status_code, 200, r.content)
        out = r.json()
        self.assertEqual((out['applied'], out['already_applied'], out['key']), (True, False, KEY))
        self.assertEqual(out['leads'], [{'lead_id': self.lead.id, 'set': {
            'disposition': 'sale', 'sat': True, 'total_cost': '$9,800', 'monthly_cost': '$180',
            'call_notes': 'Sold, two zones, financing approved', 'post_appt_notes': 'Zones: 2'},
            'appointment_move': None, 'not_written': []}])
        lead = self.fresh()
        self.assertEqual((lead.disposition, lead.sat, lead.total_cost, lead.monthly_cost, lead.post_appt_notes),
                         ('sale', True, '$9,800', '$180', 'Zones: 2'))
        self.assertEqual(lead.call_transcript,
                         '[Text 10/20 09:00 PM] Val Rep said yes to: Vera sold, $180/mo, 2 zones\nAlfred: Saved.')
        log = self.texts().get()
        self.assertEqual(log.rep, self.v_rep)
        self.assertTrue(log.transcript.startswith(f'Lead #{self.lead.id} (Vera Smith)\n[Text 10/20 09:00 PM]'))
        self.assertTrue(log.transcript.endswith(f'\n[apply · {KEY}]'))
        self.assertEqual(log.summary, 'Sold, two zones, financing approved')
        self.fired.assert_called_once()
        self.assertEqual(self.fired.call_args.args[0], 'disposition_changed')
        self.assertEqual(self.model.calls, [])          # no model call, ever

    def test_sent_again_it_writes_nothing_twice(self):
        self.assertEqual(self.apply([self.one(dict(self.SALE))]).status_code, 200)
        again = self.apply([self.one(dict(self.SALE))])
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json(), {'applied': True, 'already_applied': True, 'key': KEY, 'leads': [
            {'lead_id': self.lead.id, 'set': {}, 'appointment_move': None, 'not_written': []}]})
        self.assertEqual(self.texts().count(), 1)
        self.assertEqual(self.fresh().call_transcript.count('said yes to'), 1)
        self.fired.assert_called_once()
        # a retry after a newer text still reads as applied, never as a 409
        VoiceCallLog.all_objects.create(rep=self.v_rep, caller_number='6175550001', channel='text',
                                        transcript=f'Lead #{self.lead.id} (Vera Smith)\nlater', organization=self.ventana)
        self.assertTrue(self.apply([self.one(dict(self.SALE))]).json()['already_applied'])

    def test_another_key_is_another_apply(self):
        self.apply([self.one({'adders': 'Battery'})])
        self.before_the_next_ask()
        r = self.apply([self.one({'adders': 'Battery, panel upgrade'})], key=KEY[:-1] + '4',
                       asked_at=NOW - dt.timedelta(seconds=1))
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(r.json()['already_applied'])
        self.assertEqual(self.fresh().adders, 'Battery, panel upgrade')
        self.assertEqual(self.texts().count(), 2)

    def test_several_leads_all_or_none(self):
        second = Lead.all_objects.create(address='12 Ventana Way', homeowner_name='Walt Second', phone_number='6175551113',
                                         appointment_datetime=APPOINTMENT, organization=self.ventana)
        r = self.apply([self.one({'disposition': 'no_sale', 'sat': True, 'call_notes': 'Price too high'}),
                        self.one({'disposition': 'follow_up', 'sat': True, 'follow_up_date': '2026-10-23',
                                  'follow_up_time': '18:00'}, lead=second, said='Walt follow up Fri Oct 23 6 PM')])
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([x['lead_id'] for x in r.json()['leads']], [self.lead.id, second.id])
        self.assertEqual(self.fresh().disposition, 'no_sale')
        walt = self.fresh(second)
        self.assertEqual((walt.disposition, walt.follow_up_date, walt.follow_up_time),
                         ('follow_up', dt.date(2026, 10, 23), dt.time(18, 0)))
        self.assertEqual(self.texts().count(), 2)
        self.assertEqual(self.fired.call_count, 2)

    def test_one_refused_lead_writes_nothing_for_any(self):
        before = (self.snapshot(self.lead), self.snapshot(self.others_lead))
        r = self.apply([self.one({'disposition': 'no_sale'}), self.one({'disposition': 'sale'}, lead=self.others_lead)])
        self.assertEqual(r.status_code, 403)          # the ownership guard: another rep's lead
        self.assertIn(f'Lead {self.others_lead.id}:', r.json()['error'])
        self.assertEqual((self.snapshot(self.lead), self.snapshot(self.others_lead)), before)
        self.assertFalse(self.texts().exists())
        self.fired.assert_not_called()

    def test_a_lead_changing_hands_at_the_write_rolls_every_lead_back(self):
        second = Lead.all_objects.create(address='12 Ventana Way', homeowner_name='Walt Second', phone_number='6175551113',
                                         appointment_datetime=APPOINTMENT, organization=self.ventana)
        real, calls = alfred_text._write_exchange, []

        def second_changes_hands(lead, *args, **kwargs):
            calls.append(lead.id)
            if lead.id == second.id:
                Lead.all_objects.filter(id=second.id).update(rep=self.v_rep2)
            return real(lead, *args, **kwargs)
        before = (self.snapshot(self.lead), self.snapshot(second))
        with mock.patch('maps.alfred_text._write_exchange', second_changes_hands):
            r = self.apply([self.one({'disposition': 'no_sale'}), self.one({'disposition': 'sale'}, lead=second)])
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(calls, [self.lead.id, second.id])
        self.assertEqual(self.snapshot(self.lead), before[0])          # the first lead's write was rolled back
        self.assertFalse(self.texts().exists())
        self.fired.assert_not_called()

    def test_sutton_s_own_checks_refuse_and_nothing_is_written(self):
        before = self.snapshot(self.lead)
        for fields, field in (({'disposition': 'incomplete_deal'}, 'disposition'),     # not a rep's disposition
                              ({'disposition': 'zzz'}, 'disposition'),
                              ({'follow_up_date': '2026-10-19'}, 'follow_up_date'),    # past
                              ({'follow_up_date': '2026-13-40'}, 'follow_up_date'),
                              ({'follow_up_time': '6pm'}, 'follow_up_time')):
            r = self.apply([self.one(fields)])
            self.assertEqual(r.status_code, 422, fields)
            self.assertEqual(r.json()['problems'][0]['lead_id'], self.lead.id)
            self.assertEqual(r.json()['problems'][0]['field'], field)
        r = self.apply([self.one(move={'date': '2026-10-19', 'time': '18:00'})])          # a move into the past
        self.assertEqual((r.status_code, r.json()['problems'][0]['question']), (422, alfred_text.ASK_MOVE))
        self.assertEqual(self.snapshot(self.lead), before)
        self.assertFalse(self.texts().exists())
        self.fired.assert_not_called()

    def test_the_30_day_rule_and_its_reverse_question(self):
        r = self.apply([self.one({'disposition': 'follow_up', 'follow_up_date': '2026-12-21', 'follow_up_time': '10:00'})])
        self.assertEqual(r.json()['leads'][0]['set']['disposition'], 'future_contact')
        self.assertEqual(self.fresh().disposition, 'future_contact')
        self.before_the_next_ask()
        # a future_contact lead given a follow-up inside the month, with no outcome: follow_up or cpfu is the rep's
        r = self.apply([self.one({'follow_up_date': '2026-10-27'})], key=KEY[:-1] + '9',
                       asked_at=NOW - dt.timedelta(seconds=1))
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()['problems'], [{'lead_id': self.lead.id, 'field': 'disposition',
                                                 'question': alfred_text.ASK_CREDIT}])

    def test_the_notes_labels_merge_under_the_lock(self):
        Lead.all_objects.filter(id=self.lead.id).update(post_appt_notes='Zones: 1\nNice house', disposition='sale')
        self.apply([self.one({'zones': '3', 'system': 'heat pump'})])
        self.assertEqual(self.fresh().post_appt_notes, 'Zones: 3\nNice house\nSystem: heat pump')
        self.before_the_next_ask()
        # notes given whole keep every labelled line they lack (the text's own rule)
        self.apply([self.one({'post_appt_notes': 'Customer wants a call first'})], key=KEY[:-1] + '5',
                   asked_at=NOW - dt.timedelta(seconds=1))
        self.assertEqual(self.fresh().post_appt_notes, 'Customer wants a call first\nZones: 3\nSystem: heat pump')

    def test_what_a_text_would_not_write_is_named(self):
        Lead.all_objects.filter(id=self.lead.id).update(appointment_type='solar')
        r = self.apply([self.one({'disposition': 'sale', 'zones': '2', 'total_cost': '  '})])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['leads'][0]['not_written'], ['zones', 'total_cost'])   # zones are HVAC's; blank
        self.assertEqual(self.fresh().post_appt_notes, '')

    def test_the_call_note_is_kept_under_20_words_and_a_correction_clears_it(self):
        Lead.all_objects.filter(id=self.lead.id).update(call_notes='Sold, signed everything')
        r = self.apply([self.one({'call_notes': ' '.join(['word'] * 20)})])          # never cut short: refused
        self.assertEqual((r.status_code, r.json()['problems'][0]['field']), (422, 'call_notes'))
        self.assertEqual(self.fresh().call_notes, 'Sold, signed everything')
        self.apply([self.one({'call_notes': ' '.join(['word'] * 19)})])
        self.assertEqual(self.fresh().call_notes, ' '.join(['word'] * 19))
        self.before_the_next_ask()
        r = self.apply([self.one({'disposition': 'follow_up', 'call_notes': ''})], key=KEY[:-1] + '6',
                       asked_at=NOW - dt.timedelta(seconds=1))
        self.assertEqual(r.json()['leads'][0]['set']['call_notes'], '')
        self.assertEqual((self.fresh().disposition, self.fresh().call_notes), ('follow_up', ''))
        self.assertEqual(self.texts().order_by('-id').first().summary, 'Vera sold, $180/mo, 2 zones')

    def test_a_move_is_recorded_and_returned_never_written(self):
        before = self.fresh()
        r = self.apply([self.one({'disposition': 'cancel_door', 'sat': False},
                                 said='Vera cancelled at the door, move to Thu Oct 22 6 PM',
                                 move={'date': '2026-10-22', 'time': '18:00'})])
        self.assertEqual(r.json()['leads'][0]['appointment_move'], {'date': '2026-10-22', 'time': '18:00'})
        lead = self.fresh()
        self.assertEqual(lead.appointment_datetime, before.appointment_datetime)
        self.assertEqual(lead.disposition, 'cancel_door')
        self.assertIn('move to Thu Oct 22 6 PM', lead.call_transcript)
        self.before_the_next_ask()
        # a move alone: its exchange in the call log only, as a confirmed move alone
        r = self.apply([self.one(said='Move Vera to Thu Oct 22 7 PM', move={'date': '2026-10-22', 'time': '19:00'})],
                       key=KEY[:-1] + '7', asked_at=NOW - dt.timedelta(seconds=1))
        self.assertEqual((r.status_code, r.json()['leads'][0]['set']), (200, {}))
        self.assertEqual(self.fresh().appointment_datetime, before.appointment_datetime)
        self.assertEqual(self.texts().count(), 2)
        self.fired.assert_called_once()        # the move alone wrote no field: no webhook

    def test_a_newer_text_since_the_rep_was_asked_refuses_the_apply(self):
        VoiceCallLog.all_objects.create(rep=self.v_rep, caller_number='6175550001', channel='text',
                                        transcript=f'Lead #{self.lead.id} (Vera Smith)\nnewer', organization=self.ventana)
        before = self.snapshot(self.lead)
        r = self.apply([self.one({'disposition': 'sale'})])
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.snapshot(self.lead), before)
        # one logged before the ask is not newer; a voice call or another lead's text never counts
        VoiceCallLog.all_objects.update(created_at=ASKED - dt.timedelta(minutes=1))
        VoiceCallLog.all_objects.create(rep=self.v_rep, caller_number='6175550001', channel='voice',
                                        transcript=f'Lead #{self.lead.id} (Vera Smith)\ncall', organization=self.ventana)
        VoiceCallLog.all_objects.create(rep=self.v_rep, caller_number='6175550001', channel='text',
                                        transcript=f'Lead #{self.lead.id}0 (Someone)\nx', organization=self.ventana)
        self.assertEqual(self.apply([self.one({'disposition': 'sale'})]).status_code, 200)

    def test_the_lead_checks_of_a_text(self):
        Lead.all_objects.filter(id=self.lead.id).update(cancelled=True)
        self.assertEqual(self.apply([self.one({'disposition': 'sale'})]).status_code, 409)
        Lead.all_objects.filter(id=self.lead.id).update(cancelled=False, appointment_datetime=NOW - dt.timedelta(days=30))
        self.assertEqual(self.apply([self.one({'disposition': 'sale'})]).status_code, 409)   # out of the window
        self.assertEqual(self.apply([self.one({'disposition': 'sale'}, lead=Lead(id=987654))]).status_code, 404)
        self.assertFalse(self.texts().exists())

    def test_the_rep_by_phone(self):
        r = Client().post(URL, content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {self.v_tenant.api_key}',
                          data=json.dumps({'rep_phone': '+1 617-555-0001', 'apply': {
                              'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [self.one({'adders': 'Battery'})]}}))
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.texts().get().rep, self.v_rep)

    def test_no_model_and_no_openai_key_needed(self):
        with override_settings(OPENAI_API_KEY=''), \
                mock.patch('maps.alfred_text.build_messages', side_effect=AssertionError('no prompt')), \
                mock.patch('maps.alfred_text._complete_compose', side_effect=AssertionError('no model')):
            self.assertEqual(self.apply([self.one({'disposition': 'sale'})]).status_code, 200)
        self.assertEqual(self.model.calls, [])

    def test_asked_at_must_be_recent_and_not_ahead(self):
        self.assertEqual(self.apply([self.one({'adders': 'x'})], asked_at=NOW + dt.timedelta(minutes=6)).status_code, 400)
        self.assertEqual(self.apply([self.one({'adders': 'x'})], asked_at=NOW + dt.timedelta(minutes=4)).status_code, 200)
        self.assertEqual(self.apply([self.one({'adders': 'y'})], key=KEY[:-1] + '8',
                                    asked_at=NOW - dt.timedelta(hours=73)).status_code, 410)

    def test_bad_bodies_are_400_and_write_nothing(self):
        before = self.snapshot(self.lead)
        good = self.one({'adders': 'x'})
        bad_specs = [
            [], 'x', {'key': KEY, 'asked_at': ASKED.isoformat()}, {'key': 'short', 'asked_at': ASKED.isoformat(), 'leads': [good]},
            {'key': KEY + ' ', 'asked_at': ASKED.isoformat(), 'leads': [good]},
            {'key': KEY, 'asked_at': 'yesterday', 'leads': [good]}, {'key': KEY, 'asked_at': '2026-10-20T20:00:00', 'leads': [good]},
            {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': []},
            {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [good] * 2},
            {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [dict(good, lead_id=i) for i in range(9)]},
            {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [good], 'extra': 1},
            {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [dict(good, said='  ')]},
            {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [dict(good, said='x' * 1601)]},
            {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [dict(good, set={'appointment_datetime': 'x'})]},
            {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [dict(good, set={'rep_id': 3})]},
            {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [dict(good, set={'sat': 'yes'})]},
            {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [dict(good, set={'total_cost': 9800})]},
            {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [dict(good, set={})]},
            {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [dict(good, move={'date': '2026-10-22'})]},
            {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [dict(good, set={}, move={'date': '', 'time': ''})]},
            {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [dict(good, move={'date': '2026-10-22', 'time': ' '})]},
            {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [dict(good, lead_id='²')]},
            {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [dict(good, cancelled=True)]},
        ]
        key = self.v_tenant.api_key
        for spec in bad_specs:
            r = Client().post(URL, data=json.dumps({'rep_id': self.v_rep.id, 'apply': spec}),
                              content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {key}')
            self.assertEqual(r.status_code, 400, json.dumps(spec)[:120])
        spec = {'key': KEY, 'asked_at': ASKED.isoformat(), 'leads': [good]}
        for other in ({'lead_id': self.lead.id}, {'text': 'x'}, {'context': {}}, {'confirm_move': 'x'},
                      {'compose': {'objective': 'first_nudge'}}):
            r = Client().post(URL, data=json.dumps({'rep_id': self.v_rep.id, 'apply': spec, **other}),
                              content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {key}')
            self.assertEqual(r.status_code, 400, other)
        self.assertEqual(self.snapshot(self.lead), before)
        self.assertFalse(self.texts().exists())
        self.assertEqual(self.model.calls, [])

    def test_an_apply_is_one_count_of_the_keys_hour(self):
        with mock.patch('maps.alfred_text.TEXTS_PER_HOUR', 1):
            self.assertEqual(self.apply([self.one({'adders': 'x'})]).status_code, 200)
            self.assertEqual(self.apply([self.one({'adders': 'x'})]).status_code, 429)
        self.assertEqual(APIRateWindow.objects.get().count, 1)

    def test_the_move_confirmation_still_reads_newer_texts_the_same_way(self):
        # _texts_since now serves both: a text read after a move was asked still refuses its confirmation
        self.model.fixed = {'understood': True, 'disposition': 'cancel_door', 'sat': False, 'call_notes': 'Wants another day',
                            'appointment_moved_to_date': '2026-10-22', 'appointment_moved_to_time': '18:00'}
        token = self.text('cancelled, wants Thursday at 6').json()['pending']['token']
        self.now.return_value = NOW + dt.timedelta(seconds=1)       # the apply's log a second after the token
        self.assertEqual(self.apply([self.one({'adders': 'Battery'})], asked_at=NOW).status_code, 200)
        r = Client().post(URL, content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {self.v_tenant.api_key}',
                          data=json.dumps({'rep_id': self.v_rep.id, 'lead_id': self.lead.id, 'confirm_move': token}))
        self.assertEqual(r.status_code, 409)


class ApplyReviewTests(ApplyBase):
    """The two reviews' cases (PR #16)."""

    def second(self):
        return Lead.all_objects.create(address='12 Ventana Way', homeowner_name='Walt Second', phone_number='6175551113',
                                       appointment_datetime=APPOINTMENT, organization=self.ventana)

    def test_a_retry_after_72_hours_still_reads_already_applied(self):
        self.assertEqual(self.apply([self.one({'adders': 'Battery'})]).status_code, 200)
        self.now.return_value = NOW + dt.timedelta(hours=73)
        Lead.all_objects.filter(id=self.lead.id).update(cancelled=True)        # and the lead cancelled since
        r = self.apply([self.one({'adders': 'Battery'})])
        self.assertEqual((r.status_code, r.json()['already_applied']), (200, True))

    def test_a_key_reused_with_other_leads_is_refused(self):
        walt = self.second()
        self.apply([self.one({'adders': 'Battery'})])
        r = self.apply([self.one({'adders': 'Battery'}), self.one({'adders': 'Solar'}, lead=walt)])
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.fresh(walt).adders, '')

    def test_another_reps_same_key_is_not_their_apply(self):
        self.apply([self.one({'adders': 'Battery'})])
        r = Client().post(URL, content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {self.v_tenant.api_key}',
                          data=json.dumps({'rep_id': self.v_rep2.id, 'apply': {'key': KEY, 'asked_at': ASKED.isoformat(),
                                           'leads': [self.one({'adders': 'Heat pump'}, lead=self.others_lead)]}}))
        self.assertEqual((r.status_code, r.json()['already_applied']), (200, False))
        self.assertEqual(self.fresh(self.others_lead).adders, 'Heat pump')

    def test_a_newer_text_on_the_second_lead_only_refuses_both(self):
        walt = self.second()
        VoiceCallLog.all_objects.create(rep=self.v_rep, caller_number='6175550001', channel='text',
                                        transcript=f'Lead #{walt.id} (Walt Second)\nnewer', organization=self.ventana)
        r = self.apply([self.one({'disposition': 'sale'}), self.one({'disposition': 'no_sale'}, lead=walt)])
        self.assertEqual(r.status_code, 409)
        self.assertIn(f'Lead {walt.id}', r.json()['error'])
        self.assertEqual((self.fresh().disposition, self.fresh(walt).disposition), ('', ''))

    def test_a_refused_value_on_the_second_lead_refuses_both(self):
        walt = self.second()
        r = self.apply([self.one({'disposition': 'sale'}), self.one({'follow_up_date': '2026-10-01'}, lead=walt)])
        self.assertEqual(r.status_code, 422)
        self.assertEqual([p['lead_id'] for p in r.json()['problems']], [walt.id])
        self.assertEqual(self.fresh().disposition, '')
        self.assertFalse(self.texts().exists())

    def test_a_value_a_text_would_cut_short_is_refused(self):
        Lead.all_objects.filter(id=self.lead.id).update(disposition='sale')
        before = self.snapshot(self.lead)
        for fields in ({'adders': 'x' * 2001}, {'total_cost': '9' * 101}, {'monthly_cost': '$' + '1' * 100},
                       {'zones': '2' * 41}, {'system': 'h' * 201}, {'call_notes': 'x' * 201}):
            r = self.apply([self.one(fields)])
            self.assertEqual((r.status_code, r.json()['problems'][0]['field']), (422, next(iter(fields))), fields)
        self.assertEqual(self.snapshot(self.lead), before)
        r = self.apply([self.one({'adders': 'x' * 2000, 'total_cost': '9' * 100})])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.fresh().adders), 2000)

    def test_the_weekday_guard_reads_what_the_rep_said_yes_to(self):
        # the read-back says Friday, the date is a Thursday: held with the text's own offer, nothing saved
        r = self.apply([self.one({'follow_up_date': '2026-10-22', 'follow_up_time': '18:00'}, said='Vera follow up Fri 6 PM')])
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()['problems'][0]['question'], 'Follow up Friday, October 23 at 6:00 PM?')
        # Wednesday's read-back names the day and its date: the date it names stands
        r = self.apply([self.one({'disposition': 'follow_up', 'follow_up_date': '2026-10-22', 'follow_up_time': '18:00'},
                                 said='Vera follow up Thu Oct 22 6 PM')])
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.fresh().follow_up_date, dt.date(2026, 10, 22))

    def test_a_system_that_repeats_the_product_is_named_not_written(self):
        r = self.apply([self.one({'disposition': 'sale', 'system': 'HVAC'})])
        self.assertEqual(r.json()['leads'][0]['not_written'], ['system'])

    def test_blank_call_notes_clear_too(self):
        Lead.all_objects.filter(id=self.lead.id).update(call_notes='Old note')
        r = self.apply([self.one({'disposition': 'follow_up', 'call_notes': '   '})])
        self.assertEqual((r.json()['leads'][0]['not_written'], self.fresh().call_notes), ([], ''))


class ApplyIsolationTests(ApplyBase):
    """Team Sunshine is never reached, and apply sends nothing to anyone."""
    stub_webhooks = False

    def setUp(self):
        super().setUp()
        # the real fire_webhooks, its 60 s timer caught: nothing a refused request scheduled can fire unseen
        self.timers = _ImmediateTimers()
        self.start(mock.patch('maps.views.threading.Timer', self.timers))
        self.before = {x.pk: self.snapshot(x) for x in Lead.all_objects.order_by('pk')}

    def assertRefusedUntouched(self, r, status=403):
        self.assertEqual(r.status_code, status, r.content)
        self.assertFalse(VoiceCallLog.all_objects.exists())
        self.assertEqual({x.pk: self.snapshot(x) for x in Lead.all_objects.order_by('pk')}, self.before)
        self.assertEqual(self.timers.pending, [])
        self.assertEqual(self.model.calls, [])

    def test_a_team_sunshine_key_is_refused(self):
        r = self.apply([self.one({'disposition': 'sale'})], tenant=self.s_tenant)
        self.assertRefusedUntouched(r)
        self.assertEqual(r.json(), {'error': 'Alfred by text is only for Ventana; this key is not a Ventana key.'})
        # …even naming Team Sunshine's own rep and lead
        r = self.apply([self.one({'disposition': 'sale'}, lead=self.s_lead)], tenant=self.s_tenant, rep_id=self.s_rep.id)
        self.assertRefusedUntouched(r)
        self.assertFalse(APIRateWindow.objects.exists())

    def test_a_key_with_no_org_is_refused(self):
        # api_key_required would run it as the default inbound org, Team Sunshine
        r = self.apply([self.one({'disposition': 'sale'}, lead=self.s_lead)], tenant=self.legacy_tenant, rep_id=self.s_rep.id)
        self.assertRefusedUntouched(r)
        self.assertFalse(APIRateWindow.objects.exists())

    def test_team_sunshine_rows_are_invisible_to_a_ventana_key(self):
        self.assertRefusedUntouched(self.apply([self.one({'disposition': 'sale'}, lead=self.s_lead)]), status=404)
        self.assertRefusedUntouched(self.apply([self.one({'disposition': 'sale'})], rep_id=self.s_rep.id), status=404)
        # a Ventana lead beside a Team Sunshine one: neither is written
        self.assertRefusedUntouched(self.apply([self.one({'disposition': 'sale'}),
                                                self.one({'disposition': 'sale'}, lead=self.s_lead)]), status=404)

    def test_every_query_on_leads_and_call_logs_is_ventanas(self):
        """The scoped managers: on PostgreSQL the lock (SELECT … FOR UPDATE) and every read and write of a lead or a
        call log name Ventana's org — never Team Sunshine's, never none (an unscoped manager would lock its rows)."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as refused:
            self.apply([self.one({'disposition': 'sale'}), self.one({'disposition': 'sale'}, lead=self.s_lead)])
        with CaptureQueriesContext(connection) as saved:
            self.assertEqual(self.apply([self.one({'disposition': 'sale', 'zones': '2'})]).status_code, 200)
        touched = [q['sql'] for q in refused.captured_queries + saved.captured_queries
                   if '"maps_lead"' in q['sql'] or '"maps_voicecalllog"' in q['sql']]
        self.assertGreaterEqual(len(touched), 6)
        for sql in touched:
            ours = (f'"organization_id" = {self.ventana.id}' in sql or f'"organization_id") = {self.ventana.id}' in sql
                    or (sql.startswith('INSERT') and f', {self.ventana.id}' in sql))
            self.assertTrue(ours, sql)
            self.assertNotIn(f'"organization_id" = {self.sunshine.id}', sql)

    def test_a_ventana_apply_leaves_team_sunshine_as_it_was_and_sends_nothing(self):
        # every trigger configured for both orgs: whatever apply fired would show
        for trigger, _ in WebhookConfig.TRIGGER_CHOICES:
            WebhookConfig.objects.create(name=f'V {trigger}', trigger=trigger, organization=self.ventana,
                                         url=f'https://hub.example.invalid/ventana/{trigger}', fields=['id'])
            WebhookConfig.objects.create(name=f'TS {trigger}', trigger=trigger, organization=self.sunshine,
                                         url=f'https://hub.example.invalid/sunshine/{trigger}', fields=['id', 'disposition'])
        ts_before = [self.snapshot(x) for x in Lead.all_objects.filter(organization=self.sunshine).order_by('id')]
        ts_logs = list(VoiceCallLog.all_objects.filter(organization=self.sunshine).values_list('id', flat=True))
        fired = mock.Mock(wraps=alfred_text.fire_webhooks)

        def no_network(*args, **kwargs):
            raise AssertionError('apply opened a network connection')
        with mock.patch('maps.alfred_text.fire_webhooks', fired), \
                mock.patch('maps.views.urllib.request.urlopen') as urlopen, \
                mock.patch('maps.views.send_sms') as sms, mock.patch('maps.views.send_sms_with_result') as sms2, \
                mock.patch('socket.socket.connect', no_network):
            urlopen.return_value.status = 200
            urlopen.return_value.read.return_value = b'ok'
            r = self.apply([self.one({'disposition': 'follow_up', 'sat': True, 'follow_up_date': '2026-10-22',
                                      'follow_up_time': '18:00', 'call_notes': 'Talk to wife'},
                                     said='Vera follow up Thu Oct 22 6 PM, move to Fri Oct 23 10 AM',
                                     move={'date': '2026-10-23', 'time': '10:00'})])
            self.assertEqual(r.status_code, 200, r.content)
            self.timers.run()
        # the one thing that went anywhere: Ventana's own disposition webhook, as a text's write fires it — no
        # appointment_changed or appt_rescheduled for the move, no sat or follow-up trigger, nothing of Team Sunshine's
        self.assertEqual([c.args[0] for c in fired.call_args_list], ['disposition_changed'])
        self.assertEqual([c.args[0].full_url for c in urlopen.call_args_list],
                         ['https://hub.example.invalid/ventana/disposition_changed'])
        sms.assert_not_called()
        sms2.assert_not_called()
        self.assertEqual(GHLWebhookLog.objects.filter(organization=self.sunshine).count(), 0)
        self.assertEqual(list(GHLWebhookLog.objects.values_list('webhook_type', flat=True)), ['disposition_changed'])
        # Team Sunshine's leads and call logs exactly as before
        self.assertEqual([self.snapshot(x) for x in Lead.all_objects.filter(organization=self.sunshine).order_by('id')],
                         ts_before)
        self.assertEqual(list(VoiceCallLog.all_objects.filter(organization=self.sunshine).values_list('id', flat=True)),
                         ts_logs)
        self.assertEqual(VoiceCallLog.all_objects.get().organization_id, self.ventana.id)
