"""Failure-injection tests use immutable v8 aggregate tables, never outcomes to tune."""
from copy import deepcopy
from pathlib import Path
import json
import tempfile
import unittest

import numpy as np
import pandas as pd

from audit_v8_branch_exposure import audit_branch_samples, branch_rows
from joint_candidate_v6 import SharedFiveLeafModel
from review_v8_results import compare_source_exposure, load_shared, validate_shared

ROOT = Path(__file__).resolve().parents[1]


class V8SavedArithmeticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = ROOT/'results/v8_20261128/extended_exact_joint'
        cls.original = load_shared(directory)
        cls.status = json.loads((directory/'shared_weather_status.json').read_text(encoding='utf-8'))

    def setUp(self):
        self.tables = {key: frame.copy(deep=True) for key, frame in self.original.items()}
        self.gate = deepcopy(self.status)

    def validate(self):
        return validate_shared(self.tables, self.gate)

    def test_original_aggregate_arithmetic_closes(self):
        result = self.validate()
        self.assertEqual(result['matched_jan_aug'], 1373557)
        self.assertEqual(result['threshold_violations'], 0)

    def test_a_single_method_identity_cannot_be_swapped(self):
        self.tables['monthly'].loc[0, 'identity_sha256'] = '0'*64
        with self.assertRaisesRegex(ValueError, 'identities'):
            self.validate()

    def test_leaf_event_partition_cannot_be_forged(self):
        frame = self.tables['leaf_monthly']
        frame.loc[0, 'events'] += 1
        frame.loc[0, 'observed'] = frame.loc[0, 'events']/frame.loc[0, 'n']
        with self.assertRaisesRegex(ValueError, 'partition'):
            self.validate()

    def test_pooled_score_cannot_be_edited_alone(self):
        self.tables['pooled'].loc[0, 'brier'] += .0001
        with self.assertRaisesRegex(ValueError, 'arithmetic'):
            self.validate()

    def test_calibration_events_cannot_hide_in_a_bin(self):
        frame = self.tables['calibration']
        frame.loc[0, 'events'] += 1
        frame.loc[0, 'observed'] = frame.loc[0, 'events']/frame.loc[0, 'n']
        with self.assertRaisesRegex(ValueError, 'denominator'):
            self.validate()

    def test_daily_loss_cannot_disagree_with_monthly(self):
        self.tables['daily_losses'].loc[0, 'sum_delta'] += .1
        with self.assertRaisesRegex(ValueError, 'Daily Brier'):
            self.validate()

    def test_unregistered_daily_contrast_fails(self):
        self.tables['daily_losses'].loc[0, 'contrast'] = 'unregistered'
        with self.assertRaisesRegex(ValueError, 'contrast'):
            self.validate()

    def test_unregistered_stress_group_fails(self):
        self.tables['stress_monthly'].loc[0, 'group'] = 'unregistered'
        with self.assertRaisesRegex(ValueError, 'stress group'):
            self.validate()

    def test_structure_and_status_must_agree(self):
        self.gate['threshold_violations'] = 1
        with self.assertRaisesRegex(ValueError, 'Status inversion'):
            self.validate()

    def test_retrospective_gate_cannot_be_upgraded(self):
        self.gate['live_prediction_authorized'] = True
        with self.assertRaisesRegex(ValueError, 'gate upgraded'):
            self.validate()
        self.gate = deepcopy(self.status)
        self.gate['v7_evaluation_months_were_already_observed'] = False
        with self.assertRaisesRegex(ValueError, 'gate upgraded'):
            self.validate()


class V8BranchReferenceTests(unittest.TestCase):
    def test_risk_set_reference_cannot_disagree_with_actual_fit(self):
        frame = pd.DataFrame({'id': np.arange(100), 'state': ['cancelled', 'diverted', 'late', 'late', 'on_time']*20,
                              'completed': [False, False, True, True, True]*20,
                              'ArrDelay': [np.nan, np.nan, 60, 15, 0]*20,
                              'Origin': ['ORD']*100, 'product_id': ['product']*100,
                              'valid_from_utc': pd.to_datetime(['2026-01-01T00:00Z']*100, utc=True)})
        fit = {'random_seed': 2701, 'fit_cap': 13, 'C': .1}
        model = SharedFiveLeafModel(regularization_c=.1, fit_cap=13, seed=2701,
                                    feature_builder=lambda x: x[['id']],
                                    binary_fitter=lambda x,y,c: (float(y.mean()), [])).fit(frame, frame)
        ref = pd.concat([pd.DataFrame(model.risk_counts).assign(method=name) for name in
                         ('shared_schedule', 'shared_schedule_plus_origin_taf')], ignore_index=True)
        ref.loc[0, 'training_n'] += 1
        with self.assertRaisesRegex(ValueError, 'Reconstructed branch differs'):
            audit_branch_samples(frame, frame, fit, {'synthetic': []}, ref)
        ref.loc[0, 'training_n'] -= 1
        ref.loc[0, 'branch'] = 'unregistered'
        with self.assertRaisesRegex(ValueError, 'inventory'):
            audit_branch_samples(frame, frame, fit, {'synthetic': []}, ref)


class V8ExposureInventoryTests(unittest.TestCase):
    def fixture(self, directory):
        base = Path(directory)
        for path in ['old/source_exposure', 'old/corrected_binary', 'new/source_exposure']:
            (base/path).mkdir(parents=True)
        for name in ['exact_taf_repair_exposure.csv', 'audit_by_month.csv', 'reporting_carrier_coverage.csv', 'unknown_records.csv']:
            origin = 'source_exposure' if name.startswith('exact_') else 'corrected_binary'
            for target in [base/'old'/origin/name, base/'new/source_exposure'/name]:
                target.write_text('key,n\nfixture,3\n', encoding='utf-8')
        return base/'new', base/'old'

    def test_three_preparation_diagnostics_are_compared_not_dropped(self):
        with tempfile.TemporaryDirectory() as directory:
            new, old = self.fixture(directory)
            self.assertEqual(compare_source_exposure(new, old)['tables_compared'], 4)
            (new/'source_exposure/audit_by_month.csv').write_text('key,n\nfixture,4\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'Integer'):
                compare_source_exposure(new, old)

    def test_unregistered_exposure_table_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            new, old = self.fixture(directory)
            (new/'source_exposure/extra.csv').write_text('key,n\nfixture,3\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'inventory'):
                compare_source_exposure(new, old)


if __name__ == '__main__':
    unittest.main()
