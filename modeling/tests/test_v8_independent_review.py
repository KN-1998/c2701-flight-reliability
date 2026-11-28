"""Counterexample tests for the independent source and branch-exposure checkers."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import csv
import gzip
import hashlib
import json
import unittest

import numpy as np
import pandas as pd

from audit_v8_branch_exposure import audit_branch_samples, branch_rows, repair_mask
from joint_candidate_v6 import SharedFiveLeafModel
from review_v8_sources import audit_stage, decode_group, model_signature, original_groups

PRODUCT = '202401012320-KLOT-FTUS43-TAFORD'
RAW = b'001\nFTUS43 KLOT 012320\nTAFORD\nTAF\nKORD 012320Z 0200/0306 24004KT P6SM SCT250 PROB30 0206/0212 2SM -TSRA BKN009CB\n FM021500 VRB03KT P6SM BKN050 WS020/26045KT=\n'


class IndependentV8SourceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.raw = self.root/'raw'; self.raw.mkdir()
        (self.raw/(PRODUCT+'.txt')).write_bytes(RAW)
        receipt = {'product_id': PRODUCT, 'status': 200, 'content_type': 'text/plain',
                   'url': 'https://mesonet.agron.iastate.edu/api/1/nwstext/'+PRODUCT,
                   'bytes': len(RAW), 'sha256': hashlib.sha256(RAW).hexdigest()}
        (self.raw/'manifest.json').write_text(json.dumps([receipt]), encoding='utf-8')
        common = {'station': 'KORD', 'product_id': PRODUCT, 'issued_utc': '2024-01-01T23:20:00Z',
                  'available_utc': '2024-01-01T23:20:00Z', 'product_valid_from_utc': '2024-01-02T00:00:00Z',
                  'product_valid_to_utc': '2024-01-03T06:00:00Z'}
        groups = ['24004KT P6SM SCT250', 'FM021500 VRB03KT P6SM BKN050 WS020/26045KT']
        self.after = []
        for i, text in enumerate(groups):
            values = decode_group(text)
            fields = {name: '' if value is None else str(value) for name, value in values.items()}
            self.after.append({**common, **fields, 'segment_kind': 'initial' if i == 0 else 'FM',
                               'valid_from_utc': '2024-01-02T00:00:00Z' if i == 0 else '2024-01-02T15:00:00Z',
                               'valid_to_utc': '2024-01-02T15:00:00Z' if i == 0 else '2024-01-03T06:00:00Z',
                               'source_forecast_text': text})
        self.before = deepcopy(self.after)
        self.before[0].update(ceiling_ft_agl='900', ceiling_status='present', weather_codes='-TSRA')
        self.before[1]['wind_speed_kt'] = '45'
        self.ledger = []
        for old, new in zip(self.before, self.after):
            changes = [name for name in old if old[name] != new[name]]
            self.ledger.append({**{name: old[name] for name in ('station', 'product_id', 'valid_from_utc', 'valid_to_utc')},
                                'initial_or_fm': old['segment_kind'], 'diagnostic_flag': 'true',
                                'disposition': 'feature_fields_repaired', 'changed_fields': ' '.join(changes),
                                'old_values': json.dumps({name: old[name] for name in changes}),
                                'new_values': json.dumps({name: new[name] for name in changes}), 'original_group': new['source_forecast_text']})

    def run_audit(self):
        for name, rows in [('before', self.before), ('after', self.after)]:
            with gzip.open(self.root/(name+'.csv.gz'), 'wt', encoding='utf-8', newline='') as out:
                writer = csv.DictWriter(out, fieldnames=list(rows[0])); writer.writeheader(); writer.writerows(rows)
        with (self.root/'decisions.csv').open('w', encoding='utf-8', newline='') as out:
            writer = csv.DictWriter(out, fieldnames=list(self.ledger[0])); writer.writeheader(); writer.writerows(self.ledger)
        return audit_stage(self.root/'before.csv.gz', self.root/'after.csv.gz', self.root/'decisions.csv', self.raw)

    def test_raw_boundary_and_surface_wind_are_independently_decoded(self):
        values = original_groups(RAW, self.before[0])
        self.assertEqual(set(values), {'initial', 'FM021500'})
        self.assertNotIn('TS', values['initial'])
        self.assertEqual(decode_group(values['FM021500'])['wind_speed_kt'], 3)
        self.assertEqual(self.run_audit()['model_input_changed_segments'], 2)

    def test_receipt_hash_damage_fails(self):
        (self.raw/(PRODUCT+'.txt')).write_bytes(RAW+b' ')
        with self.assertRaisesRegex(ValueError, 'digest'):
            self.run_audit()

    def test_unregistered_or_outside_target_edits_fail(self):
        self.after[0]['gust_kt'] = '19'
        with self.assertRaises(ValueError):
            self.run_audit()

    def test_forged_ledger_old_values_fail(self):
        self.ledger[1]['old_values'] = json.dumps({'wind_speed_kt': '44'})
        with self.assertRaisesRegex(ValueError, 'Old-values'):
            self.run_audit()

    def test_disposition_cannot_hide_changed_features(self):
        self.ledger[0]['disposition'] = 'unchanged'
        with self.assertRaisesRegex(ValueError, 'Disposition'):
            self.run_audit()

    def test_duplicate_decision_and_segment_fail(self):
        self.ledger.append(deepcopy(self.ledger[0]))
        with self.assertRaisesRegex(ValueError, 'Duplicate adjudication'):
            self.run_audit()
        self.ledger.pop()
        self.before.append(deepcopy(self.before[0])); self.after.append(deepcopy(self.after[0]))
        with self.assertRaisesRegex(ValueError, 'Duplicate segment'):
            self.run_audit()

    def test_metadata_cannot_be_edited_even_with_forged_ledger(self):
        self.after[0]['available_utc'] = '2024-01-01T23:21:00Z'
        self.ledger[0]['changed_fields'] += ' available_utc'
        for which, rows in [('old_values', self.before), ('new_values', self.after)]:
            values = json.loads(self.ledger[0][which]); values['available_utc'] = rows[0]['available_utc']
            self.ledger[0][which] = json.dumps(values)
        with self.assertRaisesRegex(ValueError, 'Non-feature metadata'):
            self.run_audit()

    def test_unused_weather_code_is_not_an_actual_model_field_repair(self):
        first = self.after[0].copy(); second = first.copy(); second['weather_codes'] = '-SHSN'
        self.assertEqual(model_signature(first), model_signature(second))
        second['weather_codes'] = '-TSRA'
        self.assertNotEqual(model_signature(first), model_signature(second))


class IndependentV8BranchTests(unittest.TestCase):
    def fixture(self):
        frame = pd.DataFrame({'id': np.arange(100), 'state': ['cancelled', 'diverted', 'late', 'late', 'on_time']*20,
                              'completed': [False, False, True, True, True]*20,
                              'ArrDelay': [np.nan, np.nan, 60, 15, 0]*20})
        return frame, {'random_seed': 2701, 'fit_cap': 13, 'C': .1}

    def test_reconstructed_samples_match_actual_fit_not_restarted_seed(self):
        frame, fit = self.fixture(); captured = []
        def fitter(x, y, regularization):
            captured.append((x.id.tolist(), y.tolist()))
            return float(y.mean()), []
        model = SharedFiveLeafModel(regularization_c=.1, fit_cap=13, seed=2701,
                                    feature_builder=lambda x: x[['id']], binary_fitter=fitter).fit(frame, frame)
        draws = list(branch_rows(frame, fit))
        for actual, (_, _, selected, target) in zip(captured, draws, strict=True):
            self.assertEqual(actual, (frame.iloc[selected].id.tolist(), target[selected].tolist()))
        self.assertEqual([r['training_n'] for r in model.risk_counts], [13]*4)
        self.assertNotEqual(draws[0][2].tolist(), draws[1][2].tolist())

    def test_repair_membership_uses_station_product_and_exact_time(self):
        frame = pd.DataFrame({'Origin': ['HNL', 'ORD'], 'product_id': ['a', 'b'],
                              'valid_from_utc': pd.to_datetime(['2026-01-01Z'.replace('Z','T00:00Z')]*2, utc=True)})
        keys = [{'station': 'PHNL', 'product_id': 'a', 'valid_from_utc': '2026-01-01T00:00:00Z'}]
        np.testing.assert_array_equal(repair_mask(frame, keys), [True, False])
        with self.assertRaisesRegex(ValueError, 'Duplicate model-repair'):
            repair_mask(frame, keys*2)

    def test_completion_disagreement_fails(self):
        frame, fit = self.fixture(); frame.loc[0, 'completed'] = True
        with self.assertRaisesRegex(ValueError, 'Completion'):
            list(branch_rows(frame, fit))


if __name__ == '__main__':
    unittest.main()