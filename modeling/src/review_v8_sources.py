"""Independent offline audit of archived v8 source bytes and all changed segment rows.

This checker does not call the production TAF decoder. Its deliberately limited
US TAF token grammar fails closed; it is not a replacement general-purpose parser.
"""
from pathlib import Path
from itertools import zip_longest
from collections import Counter
from datetime import datetime, timedelta
from fractions import Fraction
import argparse
import csv
import gzip
import hashlib
import json
import re

ROOT = Path(__file__).resolve().parents[1]
KEY = ('station', 'product_id', 'valid_from_utc')
NUMERIC = {'visibility_sm', 'ceiling_ft_agl', 'wind_speed_kt', 'gust_kt'}


def require(value, message):
    if not value:
        raise ValueError(message)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def key(row):
    return tuple(row[name] for name in KEY)


def decode_group(text):
    """Decode only the tokens present in the reviewed archive; no WS wind search."""
    tokens = text.split()
    if tokens[-3:] == ['AMD', 'NOT', 'SKED']:
        tokens = tokens[:-3]
    if tokens and re.fullmatch(r'FM\d{6}', tokens[0]):
        tokens.pop(0)
    require(bool(tokens), 'Empty source group')
    wind = re.fullmatch(r'(?:\d{3}|VRB)(\d{2,3})(?:G(\d{2,3}))?KT', tokens.pop(0))
    require(wind is not None, 'Expected surface wind at group start')
    require(bool(tokens), 'Missing source visibility')
    whole = int(tokens.pop(0)) if len(tokens) > 1 and tokens[0].isdigit() else 0
    vis = re.fullmatch(r'([PM]?)(\d+(?:/\d+)?)SM', tokens.pop(0))
    require(vis is not None, 'Unsupported source visibility')
    relation, amount = vis.groups()
    value = whole + Fraction(amount) + {'P': Fraction(1, 100), 'M': -Fraction(1, 100), '': 0}[relation]
    require(value >= 0, 'Invalid source visibility')
    layers, has_cloud, unknown_ceiling, weather = [], False, False, []
    for token in tokens:
        cloud = re.fullmatch(r'(FEW|SCT|BKN|OVC|VV)(\d{3}|///)(?:CB|TCU)?', token)
        if cloud:
            has_cloud = True
            if cloud[1] in ('BKN', 'OVC', 'VV'):
                if cloud[2] == '///':
                    unknown_ceiling = True
                else:
                    layers.append(int(cloud[2])*100)
        elif token in ('SKC', 'CLR', 'NSC', 'NCD'):
            has_cloud = True
        elif token == 'NSW' or re.fullmatch(r'WS\d{3}/\d{5,6}KT', token):
            pass
        else:
            require(re.fullmatch(r'(?:(?:[+-]|VC)?(?:MI|PR|BC|DR|BL|SH|TS|FZ)?(?:DZ|RA|SN|SG|IC|PL|GR|GS|UP|BR|FG|FU|VA|DU|SA|HZ|PY|PO|SQ|FC|SS|DS){1,3}|TS|VCTS|VCSH)', token), 'Unsupported source token: '+token)
            weather.append(token)
    ceiling = min(layers) if layers and not unknown_ceiling else None
    state = 'present' if ceiling is not None else ('none' if has_cloud and not unknown_ceiling else 'unknown')
    return {'visibility_sm': float(value), 'visibility_relation': {'P': 'greater_than', 'M': 'less_than', '': 'encoded_value'}[relation],
            'ceiling_ft_agl': ceiling, 'ceiling_status': state, 'wind_speed_kt': int(wind[1]),
            'gust_kt': int(wind[2] or 0), 'weather_codes': ' '.join(weather)}


def original_groups(raw, row):
    identity = row['product_id'].split('-')
    require(len(identity) in (4, 5), 'Invalid source identity')
    stamp, office, wmo, awips = identity[:4]
    revision = identity[4:]
    lines = [' '.join(line.split()) for line in raw.decode('ascii').strip().splitlines()]
    require(lines.count(' '.join([wmo, office, stamp[-6:], *revision])) == 1 and lines.count(awips) == 1, 'Source WMO/AWIPS/revision identity differs')
    require(awips == 'TAF'+row['station'][1:], 'Source station differs')
    require(datetime.fromisoformat(row['issued_utc']).strftime('%Y%m%d%H%M') == stamp, 'Source issue date differs')
    body = ' '.join(lines)
    issued = datetime.fromisoformat(row['issued_utc']).strftime('%d%H%MZ')
    head = re.search(r'\b'+re.escape(row['station']+' '+issued)+r' (\d{4})/(\d{4}) ', body)
    require(head is not None and body.endswith('=') and body.count('=') == 1, 'Missing unique source body')
    for value, field in zip(head.groups(), ('product_valid_from_utc', 'product_valid_to_utc')):
        date = datetime.fromisoformat(row[field])
        accepted = {date.strftime('%d%H')}
        if date.hour == 0:
            accepted.add((date-timedelta(days=1)).strftime('%d')+'24')
        require(value in accepted, 'Source validity differs')
    chunks = re.split(r'\s+(?=(?:FM\d{6}|TEMPO|PROB30|PROB40|BECMG)(?:\s|$))', body[head.end():-1].strip())
    result = {'initial': chunks[0]}
    for chunk in chunks[1:]:
        token = chunk.split()[0]
        if token.startswith('FM'):
            require(token not in result, 'Duplicate prevailing FM group')
            result[token] = chunk
    return result


def read_receipts(directory):
    records = json.loads((directory/'manifest.json').read_text(encoding='utf-8'))
    output = {}
    for row in records:
        product = row['product_id']
        require(product not in output and re.fullmatch(r'\d{12}-[A-Z]{4}-[A-Z]{4}\d{2}-TAF[A-Z]{3}(?:-[A-Z]{3})?', product), 'Unsafe/duplicate source identity')
        path = directory/(product+'.txt')
        require(row['status'] == 200 and row['content_type'].startswith('text/plain') and row['url'] == 'https://mesonet.agron.iastate.edu/api/1/nwstext/'+product, 'Invalid source receipt')
        require(path.stat().st_size == row['bytes'] and digest(path) == row['sha256'], 'Source receipt digest differs')
        output[product] = path.read_bytes()
    return output


def model_signature(row):
    numbers = tuple(float(row[name]) if row[name] else None for name in ('visibility_sm', 'ceiling_ft_agl', 'wind_speed_kt', 'gust_kt'))
    visibility, ceiling, _, _ = numbers
    adverse = ((visibility is not None and visibility < 3) or (ceiling is not None and ceiling < 1000)
               or bool(re.search('TS|FZRA', row['weather_codes'])))
    return (*numbers, int(row['ceiling_status'] == 'none'), int(adverse))


def audit_stage(before, after, decisions, raw_directory):
    with decisions.open(encoding='utf-8', newline='') as stream:
        ledger_rows = list(csv.DictReader(stream))
    ledger = {key(row): row for row in ledger_rows}
    require(len(ledger) == len(ledger_rows), 'Duplicate adjudication key')
    sources = read_receipts(raw_directory)
    require(set(sources) == {row['product_id'] for row in ledger_rows}, 'Source/decision product inventory differs')
    parsed, seen, changed_keys, stats, fields = {}, set(), [], Counter(), Counter()
    with gzip.open(before, 'rt', encoding='utf-8', newline='') as a, gzip.open(after, 'rt', encoding='utf-8', newline='') as b:
        ra, rb = csv.DictReader(a), csv.DictReader(b)
        require(ra.fieldnames == rb.fieldnames, 'Segment schema differs')
        for old, new in zip_longest(ra, rb):
            require(old is not None and new is not None and key(old) == key(new), 'Segment row inventory/order differs')
            identity = key(old)
            require(identity not in seen, 'Duplicate segment identity')
            seen.add(identity)
            changes = {name for name in old if old[name] != new[name]}
            if identity in ledger:
                entry = ledger[identity]
                if old['product_id'] not in parsed:
                    parsed[old['product_id']] = original_groups(sources[old['product_id']], old)
                label = 'initial' if old['segment_kind'] == 'initial' else 'FM'+datetime.fromisoformat(old['valid_from_utc']).strftime('%d%H%M')
                group = parsed[old['product_id']].pop(label, None)
                require(group is not None and group == entry['original_group'], 'Decision original group differs')
                decoded = decode_group(group)
                for name, expected in decoded.items():
                    actual = float(new[name]) if name in NUMERIC and new[name] else (None if name in NUMERIC else new[name])
                    require(actual == expected, 'Corrected source value differs: '+name)
                registered = set(entry['changed_fields'].split())
                require(changes == registered, 'Unregistered source edit')
                require(changes <= NUMERIC | {'weather_codes', 'ceiling_status', 'visibility_relation', 'source_forecast_text'}, 'Non-feature metadata edit')
                require(new['source_forecast_text'] == group, 'Corrected attached text differs from raw group')
                expected_disposition = ('feature_fields_repaired' if changes - {'source_forecast_text', 'visibility_relation'} else ('text_or_relation_repaired' if changes else 'unchanged'))
                require(entry['disposition'] == expected_disposition, 'Disposition differs from actual field changes')
                require(json.loads(entry['old_values']) == {name: old[name] for name in changes}, 'Old-values ledger differs')
                require(json.loads(entry['new_values']) == {name: new[name] for name in changes}, 'New-values ledger differs')
                require(entry['valid_to_utc'] == old['valid_to_utc'] == new['valid_to_utc'], 'Segment timing changed')
                stats['adjudicated_groups'] += 1
                stats[entry['disposition']] += 1
            else:
                require(not changes, 'Non-adjudicated segment changed')
            if model_signature(old) != model_signature(new):
                changed_keys.append(dict(zip(KEY, identity)))
            fields.update(changes)
            stats['all_segments'] += 1
    require(set(ledger).issubset(seen) and not any(parsed.values()), 'Unmatched decision/source group')
    return {'counts': dict(stats), 'changed_fields': dict(sorted(fields.items())), 'model_input_changed_segments': len(changed_keys),
            'changed_model_keys': changed_keys, 'source_products': len(sources),
            'input_sha256': {name: digest(path) for name, path in (('before', before), ('after', after), ('decisions', decisions), ('source_manifest', raw_directory/'manifest.json'))}}


def audit_sources():
    source = ROOT/'data/taf_v8'
    stages = [('primary_exact', ROOT/'data/taf_v7/taf_prevailing_normalized.csv.gz', source),
              ('additional_exact', source/'taf_prevailing_corrected.csv.gz', source/'extended_exact')]
    results = {name: audit_stage(before, directory/'taf_prevailing_corrected.csv.gz', directory/'exact_product_adjudication.csv', directory/'original_products') for name, before, directory in stages}
    exact_products = set()
    for _, _, directory in stages:
        exact_products.update(read_receipts(directory/'original_products'))
    challenge = json.loads((source/'vrb_source_challenge/CHALLENGE_RECEIPT.json').read_text(encoding='utf-8'))
    samples = json.loads((source/'taf_vrb_sensitivity_manifest.json').read_text(encoding='utf-8'))['raw_challenge_samples']
    require(challenge['sensitivity_manifest_sha256'] == digest(source/'taf_vrb_sensitivity_manifest.json'), 'VRB challenge manifest differs')
    receipts = {row['product_id']: row for row in challenge['retrievals']}
    require(len(receipts) == len(challenge['retrievals']) == len(samples), 'VRB challenge inventory differs')
    # Recover original segment metadata, never outcome-based sampling.
    with gzip.open(source/'taf_prevailing_corrected.csv.gz', 'rt', encoding='utf-8', newline='') as stream:
        wanted = {key(row) for row in samples}
        rows = {key(row): row for row in csv.DictReader(stream) if key(row) in wanted}
    for sample in samples:
        product = sample['product_id']; receipt = receipts[product]
        path = source/'vrb_source_challenge'/(product+'.txt')
        require(receipt['status'] == 200 and receipt['type'].startswith('text/plain') and receipt['url'] == 'https://mesonet.agron.iastate.edu/api/1/nwstext/'+product and digest(path) == receipt['sha256'] and path.stat().st_size == receipt['bytes'], 'VRB source receipt differs')
        row = rows[key(sample)]
        groups = original_groups(path.read_bytes(), row)
        label = 'initial' if row['segment_kind'] == 'initial' else 'FM'+datetime.fromisoformat(row['valid_from_utc']).strftime('%d%H%M')
        require(groups[label] == sample['source_forecast_text'], 'VRB challenge attached text differs')
        values = decode_group(groups[label])
        require(float(sample['wind_speed_kt']) == values['wind_speed_kt'] and float(sample['gust_kt']) == values['gust_kt'], 'VRB source wind differs')
    return {'status': 'OFFLINE_EXACT_SOURCE_AUDIT_PASSED', 'stages': results,
            'vrb_challenge': {'samples': len(samples), 'products_overlapping_exact': len(set(receipts)&exact_products),
                              'scope': 'Targeted fixed-hash challenge, not a corpus-wide random accuracy estimate'},
            'new_network_retrieval': False, 'all_archived_weather_semantics_verified': False,
            'live_prediction_authorized': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    require(not args.out.exists(), 'Use a new source audit report path')
    result = audit_sources()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(json.dumps({name: {k: v for k, v in row.items() if k not in ('changed_model_keys', 'input_sha256')} for name, row in result['stages'].items()}, indent=2))


if __name__ == '__main__':
    main()