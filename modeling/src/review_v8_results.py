"""Cross-check v8 saved/replayed score arithmetic without approving unseen/live use."""
from pathlib import Path
import argparse
import json
import shutil
import tempfile

import numpy as np
import pandas as pd

from joint_candidate_v6 import LEAVES
from review_v6_evidence import compare_csv_trees
from review_v8_sources import digest, require
from run_study_v7 import ROOT, pooled
from weather_joint_v8 import ALL, FALLBACK, JAN_AUG, MATCHED, SCHEDULE, SEPTEMBER, WEATHER

ATOL = 1e-10  # Engineering replay tolerance; not a statistical uncertainty bound.
KEY = ['period', 'scope', 'threshold_minutes', 'method']
VARIANTS = ('corrected_binary', 'vrb_sensitivity', 'joint', 'extended_exact_binary', 'extended_exact_joint')


def close(a, b, message):
    require(np.allclose(a, b, atol=ATOL, rtol=0, equal_nan=False), message)


def counts(frame):
    require(np.isfinite(frame[['n', 'events']]).all().all(), 'Nonfinite count')
    require(((frame.n > 0) & (frame.events >= 0) & (frame.events <= frame.n)).all(), 'Invalid count')
    require((frame[['n', 'events']] % 1).eq(0).all().all(), 'Fractional count')
    close(frame.observed, frame.events/frame.n, 'Observed/event arithmetic differs')
    require(frame[['observed', 'predicted', 'brier']].ge(0).all().all() and frame[['observed', 'predicted', 'brier']].le(1).all().all(), 'Invalid score probability')
    require(np.isfinite(frame[['observed', 'predicted', 'brier']]).all().all(), 'Nonfinite score')


def same_frame(a, b, keys):
    require(not a.duplicated(keys).any() and not b.duplicated(keys).any(), 'Duplicate score identity')
    a, b = (frame.sort_values(keys).reset_index(drop=True) for frame in (a, b))
    require(list(a.columns) == list(b.columns) and a.shape == b.shape, 'Score inventory/schema differs')
    for name in a:
        require(a[name].isna().eq(b[name].isna()).all(), 'Score missingness differs')
        if name in ('n', 'events', 'months', 'threshold_minutes') or name in keys or not pd.api.types.is_numeric_dtype(a[name]):
            require(a[name].fillna('').eq(b[name].fillna('')).all(), 'Score identity/count differs: '+name)
        else:
            close(a[name], b[name], 'Score arithmetic differs: '+name)


def check_pooled(monthly, saved, extras=()):
    actual = pooled(monthly, extras=extras)
    same_frame(saved[list(actual.columns)], actual, ['scope', 'threshold_minutes', 'method', *extras])


def check_bins(monthly, bins):
    require(not bins.duplicated(KEY+['lower', 'upper']).any(), 'Duplicate calibration bin')
    require((bins[['n', 'events']] % 1).eq(0).all().all(), 'Fractional calibration count')
    require(((bins.n > 0) & (bins.events >= 0) & (bins.events <= bins.n)).all(), 'Invalid calibration count')
    close(bins.observed, bins.events/bins.n, 'Calibration observed count differs')
    close(bins.upper-bins.lower, .1, 'Calibration bin width differs')
    close(bins.lower*10, np.round(bins.lower*10), 'Nondecile calibration bin')
    require((bins.lower.ge(0) & bins.upper.le(1) & bins.predicted.ge(bins.lower) & bins.predicted.le(bins.upper)).all(), 'Calibration mean outside bin')
    require(set(map(tuple, bins[KEY].to_numpy())) == set(map(tuple, monthly[KEY].to_numpy())), 'Calibration row inventory differs')
    for values, group in bins.groupby(KEY):
        selected = monthly.set_index(KEY).loc[values]
        require(group.n.sum() == selected.n and group.events.sum() == selected.events, 'Calibration denominator differs')
        close(np.average(group.predicted, weights=group.n), selected.predicted, 'Calibration weighted prediction differs')


def check_monthly(monthly, methods, shared):
    require(not monthly.duplicated(KEY).any(), 'Duplicate monthly score')
    require(set(monthly.period) == {f'2026-{i:02}' for i in range(1, 10)}, 'Missing/unexpected month')
    for period, rows in monthly.groupby('period'):
        require(set(rows.threshold_minutes) == {15, 60} and len(rows) == len(methods)*2 and set(rows.method) == set(methods), 'Missing score method/threshold')
        require(rows.n.nunique() == rows.identity_sha256.nunique() == 1, 'Unpaired monthly identities/counts')
        require(rows.identity_sha256.str.fullmatch('[a-f0-9]{64}').all(), 'Invalid stable identity digest')
        expected = (JAN_AUG if period < '2026-09' else SEPTEMBER) if shared else ('frozen_followup' if period < '2026-09' else 'previously_reviewed')
        require(rows.scope.eq(expected).all(), 'Retrospective month scope differs')
        for _, threshold in rows.groupby('threshold_minutes'):
            require(threshold.events.nunique() == 1, 'Unpaired outcomes')
    counts(monthly)
    require(np.isfinite(monthly.log_loss).all() and monthly.log_loss.ge(0).all(), 'Invalid log loss')


def check_stress(monthly, stress, saved):
    require(not stress.duplicated(KEY+['group']).any(), 'Duplicate stress score')
    counts(stress)
    require(set(stress.group) == {'adverse_forecast', 'no_adverse_signal', 'holiday_proxy_window', 'other_calendar_days'}, 'Unexpected stress group')
    for left, right in [('adverse_forecast', 'no_adverse_signal'), ('holiday_proxy_window', 'other_calendar_days')]:
        pair = stress.loc[stress.group.isin([left, right])]
        for values, group in pair.groupby(KEY):
            row = monthly.set_index(KEY).loc[values]
            require(group.n.sum() == row.n and group.events.sum() == row.events, 'Stress partition denominator differs')
            for name in ('predicted', 'brier', 'log_loss'):
                close(np.average(group[name], weights=group.n), row[name], 'Stress partition score differs')
        require(set(map(tuple, pair[KEY].to_numpy())) == set(map(tuple, monthly[KEY].to_numpy())), 'Missing stress partition')
    check_pooled(stress, saved, extras=('group',))


def load_shared(directory):
    return {path.stem.removeprefix('shared_weather_'): pd.read_csv(path) for path in directory.glob('shared_weather_*.csv')}


def validate_shared(tables, status):
    monthly, full = tables['monthly'], tables['fallback_monthly']
    check_monthly(monthly, (SCHEDULE, WEATHER), True)
    check_monthly(full, (SCHEDULE, FALLBACK), True)
    for suffix, frame in [('', monthly), ('fallback_', full)]:
        check_pooled(frame, tables[suffix+'pooled'])
        check_bins(frame, tables[suffix+'calibration'])
    check_stress(monthly, tables['stress_monthly'], tables['stress_pooled'])
    structure, leaves = tables['structure'], tables['leaf_monthly']
    require(not structure.duplicated(['period', 'population', 'method']).any(), 'Duplicate structural row')
    require(not leaves.duplicated(['period', 'population', 'method', 'leaf']).any(), 'Duplicate leaf row')
    counts(leaves)
    expected_groups = {(p, population, method) for p in monthly.period.unique() for population, methods in [(MATCHED, (SCHEDULE, WEATHER)), (ALL, (SCHEDULE, FALLBACK))] for method in methods}
    require(set(map(tuple, structure[['period', 'population', 'method']].to_numpy())) == expected_groups, 'Structural inventory differs')
    require(set(map(tuple, leaves[['period', 'population', 'method']].to_numpy())) == expected_groups, 'Leaf inventory differs')
    require(np.isfinite(structure[['min_leaf_probability', 'max_leaf_sum_error', 'max_threshold_reconstruction_error', 'threshold_violations', 'max_p60_minus_p15']]).all().all(), 'Nonfinite structural result')
    require(structure.threshold_violations.eq(0).all() and structure.min_leaf_probability.ge(0).all() and structure.min_leaf_probability.le(1).all() and structure.max_p60_minus_p15.le(0).all(), 'Invalid nested structure')
    require(structure[['max_leaf_sum_error', 'max_threshold_reconstruction_error']].ge(0).all().all() and structure[['max_leaf_sum_error', 'max_threshold_reconstruction_error']].le(1e-12).all().all(), 'Structural reconstruction error')
    for (period, population, method), group in leaves.groupby(['period', 'population', 'method']):
        require(set(group.leaf) == set(LEAVES) and len(group) == 5, 'Incomplete five-leaf partition')
        group = group.set_index('leaf').loc[list(LEAVES)]
        scores = (monthly if population == MATCHED else full)
        scores = scores.loc[scores.period.eq(period) & scores.method.eq(method)].set_index('threshold_minutes')
        require(group.n.eq(scores.n.iloc[0]).all() and group.events.sum() == group.n.iloc[0], 'Leaf denominator/partition differs')
        require(group.identity_sha256.eq(scores.identity_sha256.iloc[0]).all() and group.scope.eq(scores.scope.iloc[0]).all(), 'Leaf identity/scope differs')
        close(group.predicted.sum(), 1, 'Mean leaf probabilities do not close')
        for threshold, end in [(15, 4), (60, 3)]:
            require(group.events.iloc[:end].sum() == scores.loc[threshold].events, 'Leaf event reconstruction differs')
            close(group.predicted.iloc[:end].sum(), scores.loc[threshold].predicted, 'Leaf threshold reconstruction differs')
        st = structure.loc[structure.period.eq(period) & structure.population.eq(population) & structure.method.eq(method)].iloc[0]
        require(st.n == group.n.iloc[0] and st.identity_sha256 == group.identity_sha256.iloc[0] and st.scope == group.scope.iloc[0], 'Structural identity differs')
    daily = tables['daily_losses']
    require(not daily.duplicated(['date', 'threshold_minutes', 'contrast']).any(), 'Duplicate daily loss row')
    require(set(daily.contrast) == {WEATHER+'_minus_'+SCHEDULE, FALLBACK+'_minus_'+SCHEDULE}, 'Unexpected daily contrast')
    require(daily.date.str.fullmatch(r'2026-0[1-9]-[0-3][0-9]').all(), 'Unexpected daily date')
    require(set(daily.threshold_minutes) == {15, 60} and daily.n.gt(0).all() and daily.n.mod(1).eq(0).all() and np.isfinite(daily.sum_delta).all(), 'Invalid daily loss')
    for period in monthly.period.unique():
        for threshold in (15, 60):
            matched = monthly.loc[monthly.period.eq(period) & monthly.threshold_minutes.eq(threshold)].set_index('method')
            whole = full.loc[full.period.eq(period) & full.threshold_minutes.eq(threshold)].set_index('method')
            require(whole.n.iloc[0] >= matched.n.iloc[0] and whole.events.iloc[0] >= matched.events.iloc[0], 'Fallback population is not a superset')
            for metric in ('brier', 'predicted', 'log_loss'):
                close((matched.loc[WEATHER, metric]-matched.loc[SCHEDULE, metric])*matched.n.iloc[0], (whole.loc[FALLBACK, metric]-whole.loc[SCHEDULE, metric])*whole.n.iloc[0], 'Fallback difference fails unmatched-identity decomposition')
            for contrast, scores, augmented in [(WEATHER+'_minus_'+SCHEDULE, matched, WEATHER), (FALLBACK+'_minus_'+SCHEDULE, whole, FALLBACK)]:
                daily = tables['daily_losses']
                rows = daily.loc[daily.date.str.startswith(period) & daily.threshold_minutes.eq(threshold) & daily.contrast.eq(contrast)]
                require(not rows.date.duplicated().any() and rows.n.sum() == scores.n.iloc[0], 'Daily exposure differs')
                close(rows.sum_delta.sum()/rows.n.sum(), scores.loc[augmented].brier-scores.loc[SCHEDULE].brier, 'Daily Brier difference differs')
    require(status['v7_evaluation_months_were_already_observed'] is True and status['live_prediction_authorized'] is False and status['later_month_scoring_completed'] is False, 'Retrospective gate upgraded')
    require(status['threshold_violations'] == int(structure.threshold_violations.sum()), 'Status inversion count differs')
    close(status['max_leaf_sum_error'], structure.max_leaf_sum_error.max(), 'Status leaf error differs')
    close(status['max_reconstruction_error'], structure.max_threshold_reconstruction_error.max(), 'Status reconstruction error differs')
    return {'months': monthly.period.nunique(), 'matched_jan_aug': int(monthly.loc[monthly.scope.eq(JAN_AUG) & monthly.method.eq(WEATHER) & monthly.threshold_minutes.eq(60), 'n'].sum()), 'structure_rows': len(structure), 'leaf_rows': len(leaves), 'threshold_violations': int(structure.threshold_violations.sum())}



def compare_source_exposure(results, archive):
    """Original exposure archive omitted three prepare() diagnostics; compare explicitly."""
    original = {'exact_taf_repair_exposure.csv'}
    diagnostics = {'audit_by_month.csv', 'reporting_carrier_coverage.csv', 'unknown_records.csv'}
    require({p.relative_to(archive/'source_exposure').as_posix() for p in (archive/'source_exposure').rglob('*.csv')} == original,
            'Unexpected archived source-exposure inventory')
    require({p.relative_to(results/'source_exposure').as_posix() for p in (results/'source_exposure').rglob('*.csv')} == original | diagnostics,
            'Unexpected replay source-exposure inventory')
    with tempfile.TemporaryDirectory(prefix='c2701-v8-reference-') as tmp:
        staged = Path(tmp)
        for name in original | diagnostics:
            origin = 'source_exposure' if name in original else 'corrected_binary'
            shutil.copyfile(archive/origin/name, staged/name)
        report = compare_csv_trees(results/'source_exposure', staged, atol=ATOL)
    report['original_exposure_tables'] = sorted(original)
    report['additional_prepare_diagnostics_compared_to_archived_corrected_binary'] = sorted(diagnostics)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', type=Path, required=True)
    parser.add_argument('--archive', type=Path, default=ROOT/'results/v8_20261128')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    require(not args.out.exists(), 'Use a new result audit report')
    comparisons, arithmetic = {}, {}
    for name in (*VARIANTS, 'source_exposure'):
        comparisons[name] = (compare_source_exposure(args.results, args.archive) if name == 'source_exposure'
                             else compare_csv_trees(args.results/name, args.archive/name, atol=ATOL))
        directory = args.results/name
        if name in ('joint', 'extended_exact_joint'):
            arithmetic[name] = validate_shared(load_shared(directory), json.loads((directory/'shared_weather_status.json').read_text(encoding='utf-8')))
        elif name != 'source_exposure':
            monthly = pd.read_csv(directory/'taf_monthly.csv')
            check_monthly(monthly, ('schedule_proxy_only', 'schedule_plus_origin_taf'), False)
            check_pooled(monthly, pd.read_csv(directory/'taf_pooled.csv'))
            check_bins(monthly, pd.read_csv(directory/'taf_calibration.csv'))
            check_stress(monthly, pd.read_csv(directory/'taf_stress_monthly.csv'), pd.read_csv(directory/'taf_stress_pooled.csv'))
    result = {'status': 'V8_REPLAY_TABLES_AND_ARITHMETIC_PASSED', 'tables_compared': sum(row['tables_compared'] for row in comparisons.values()),
              'original_saved_tables_compared': sum(row['tables_compared'] for row in comparisons.values())-3,
              'additional_prepare_diagnostics_compared': 3,
              'maximum_observed_abs_difference': max(row['maximum_observed_abs_difference'] for row in comparisons.values()),
              'comparisons': comparisons, 'arithmetic': arithmetic, 'new_unseen_validation': False, 'live_prediction_authorized': False,
              'checker_sha256': digest(Path(__file__))}
    args.out.write_text(json.dumps(result, indent=2)+'\n', encoding='utf-8')
    print(json.dumps({k: v for k, v in result.items() if k != 'comparisons'}, indent=2))


if __name__ == '__main__':
    main()