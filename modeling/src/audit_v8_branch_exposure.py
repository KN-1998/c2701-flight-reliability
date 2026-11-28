"""Trace raw-source model-field repairs into each actual five-leaf risk-set sample.

Binary 50,000-row exposure is not the exposure of every shared-tree branch.
No model coefficients, probabilities, training windows or source rows are changed.
"""
from pathlib import Path
import argparse
import json

import numpy as np
import pandas as pd

from predeparture_v7 import ORIGIN_STATION, read_taf
from review_v8_sources import require
from run_study_v7 import ROOT, attach, groups, identity_digest, new_directory, prepare, sample_weather_rows, save_json, sha
from run_weather_v8 import V7_PRODUCTS, protocol_for_months

BRANCH_NAMES = ('cancel', 'divert_given_not_cancel', 'delay60_given_completed',
                'delay15_given_completed_and_below60')


def branch_rows(frame, fit):
    """Reconstruct ordered seeded branch draws independently of model.fit."""
    completed = frame.state.isin(['on_time', 'late']).to_numpy()
    require(np.array_equal(completed, frame.completed.to_numpy()), 'Completion/state disagreement')
    delay = frame.ArrDelay.to_numpy(dtype=float, na_value=np.nan)
    masks = (np.ones(len(frame), dtype=bool), frame.state.ne('cancelled').to_numpy(),
             completed, completed & (delay < 60))
    targets = (frame.state.eq('cancelled').to_numpy(), frame.state.eq('diverted').to_numpy(),
               completed & (delay >= 60), completed & (delay >= 15) & (delay < 60))
    generator = np.random.default_rng(fit['random_seed'])
    for name, mask, target in zip(BRANCH_NAMES, masks, targets, strict=True):
        positions = np.flatnonzero(mask)
        if len(positions) > fit['fit_cap']:
            selected = np.sort(generator.choice(positions, fit['fit_cap'], replace=False))
        else:
            selected = positions
        yield name, positions, selected, target


def repair_mask(frame, keys):
    require(frame.index.is_unique, 'Duplicate audited flight index')
    entries = pd.DataFrame(keys, columns=['station', 'product_id', 'valid_from_utc'])
    require(not entries.duplicated().any(), 'Duplicate model-repair segment key')
    entries['valid_from_utc'] = pd.to_datetime(entries.valid_from_utc, utc=True, format='mixed').astype('datetime64[ns, UTC]')
    lookup = pd.MultiIndex.from_frame(entries)
    actual = pd.MultiIndex.from_arrays([frame.Origin.map(ORIGIN_STATION), frame.product_id, frame.valid_from_utc])
    return actual.isin(lookup)


def audit_branch_samples(train, cal, fit, repairs, reference):
    require(set(reference.method) == {'shared_schedule', 'shared_schedule_plus_origin_taf'}, 'Shared reference method inventory differs')
    require(not reference.duplicated(['method', 'branch']).any(), 'Duplicate shared risk-set reference')
    require(set(reference.branch) == set(BRANCH_NAMES) and len(reference) == 8, 'Shared reference branch inventory differs')
    rows = []
    training = list(branch_rows(train, fit))
    # Calibration uses all of each conditional risk set, never the fit-cap draw.
    calibrating = list(branch_rows(cal, fit))
    for scenario, keys in repairs.items():
        train_hits, cal_hits = repair_mask(train, keys), repair_mask(cal, keys)
        for (name, pool, sampled, y), (cal_name, cal_pool, _, cy) in zip(training, calibrating, strict=True):
            require(name == cal_name, 'Branch ordering differs')
            ref = reference.loc[reference.branch.eq(name)]
            require(len(ref) == 2, 'Missing branch reference')
            expected = {'training_available': len(pool), 'training_available_events': int(y[pool].sum()),
                        'training_n': len(sampled), 'training_events': int(y[sampled].sum()),
                        'calibration_n': len(cal_pool), 'calibration_events': int(cy[cal_pool].sum())}
            for field, value in expected.items():
                require(ref[field].eq(value).all(), 'Reconstructed branch differs: '+name+'/'+field)
            for role, frame, positions, hits, target in (
                    ('fit_pool', train, pool, train_hits, y), ('fit_sample', train, sampled, train_hits, y),
                    ('calibration', cal, cal_pool, cal_hits, cy)):
                selected = frame.iloc[positions]
                rows.append({'scenario': scenario, 'branch': name, 'role': role, 'n': len(positions),
                             'events': int(target[positions].sum()), 'model_field_repair_matches': int(hits[positions].sum()),
                             'sample_identity_sha256': identity_digest(selected) if role != 'fit_pool' else '',
                             'scope': 'Reconstructed ordered draws; same frame/risk sets/seed/cap as both fitted candidates'})
    return pd.DataFrame(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-audit', type=Path, required=True)
    parser.add_argument('--reference', type=Path, default=ROOT/'results/v8_20261128/extended_exact_joint/shared_weather_risk_sets.csv')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    source = json.loads(args.source_audit.read_text(encoding='utf-8'))
    require(source['status'] == 'OFFLINE_EXACT_SOURCE_AUDIT_PASSED', 'Source audit not passed')
    repairs = {name: item['changed_model_keys'] for name, item in source['stages'].items()}
    protocol = protocol_for_months()
    new_directory(args.out)
    train, cal, test = prepare(ROOT/'data', protocol, args.out)
    taf = read_taf(ROOT/'data/taf_v8/extended_exact/taf_prevailing_corrected.csv.gz', V7_PRODUCTS)
    train = attach(train, taf, protocol['information_experiment'])
    cal = attach(cal, taf, protocol['information_experiment'])
    reference = pd.read_csv(args.reference)
    branches = audit_branch_samples(train, cal, protocol['fit_scope'], repairs, reference)
    branches.to_csv(args.out/'shared_branch_repair_exposure.csv', index=False)
    population = []
    for scenario, keys in repairs.items():
        for role, period, frame in [('fit_pool', 'all', train), ('binary_fit_sample', 'all', sample_weather_rows(train, protocol['fit_scope'])),
                                   ('calibration', 'all', cal)]:
            population.append({'scenario': scenario, 'role': role, 'period': period, 'n': len(frame),
                               'model_field_repair_matches': int(repair_mask(frame, keys).sum())})
    del train, cal
    for period, frame in groups(test):
        matched = attach(frame, taf, protocol['information_experiment'])
        for scenario, keys in repairs.items():
            population.append({'scenario': scenario, 'role': 'historical_score', 'period': period, 'n': len(matched),
                               'model_field_repair_matches': int(repair_mask(matched, keys).sum())})
    pd.DataFrame(population).to_csv(args.out/'model_repair_population_exposure.csv', index=False)
    save_json({'status': 'BRANCH_SOURCE_EXPOSURE_RECONSTRUCTED', 'source_audit_sha256': sha(args.source_audit),
               'reference_risk_counts_sha256': sha(args.reference), 'no_model_refit_in_this_audit': True,
               'binary_sample_is_not_every_branch_sample': True, 'live_prediction_authorized': False}, args.out/'branch_exposure_status.json')
    print(branches.loc[branches.role.eq('fit_sample'), ['scenario', 'branch', 'n', 'model_field_repair_matches']].to_string(index=False))


if __name__ == '__main__':
    main()