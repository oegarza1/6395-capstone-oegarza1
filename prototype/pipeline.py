"""Offline validation, reviewed peer membership, and separated issue-share analysis."""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime
from fractions import Fraction
import gzip
import hashlib
import io
import json
from pathlib import Path
import platform
import re

ROOT = Path(__file__).resolve().parents[1]
PRODUCT = 'Money transfer, virtual currency, or money service'
DOMESTIC = 'Domestic (US) money transfer'
INTERNATIONAL = 'International money transfer'
VIRTUAL = 'Virtual currency'
VIEWS = (DOMESTIC, INTERNATIONAL, VIRTUAL)
FIELDS = ('complaint_id', 'date_received', 'product', 'sub_product', 'company', 'issue', 'company_response', 'timely')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def normalized(value):
    return re.sub(r'[^a-z0-9]', '', value.lower())


def missing(value):
    return value is None or str(value).strip().lower() in ('', 'none', 'null')


def registry_candidates(registry):
    index = defaultdict(set)
    excluded = []
    for number, entry in enumerate(registry, start=2):
        if None in entry or any(v is None for v in entry.values()) or missing(entry.get('LEGAL NAME')):
            excluded.append({'source_row': number, 'text': entry.get('LEGAL NAME'), 'reason': 'incomplete_registry_row'})
            continue
        for field in ('LEGAL NAME', 'DBA NAME'):
            if entry[field].strip():
                index[normalized(entry[field])].add(number)
    return index, excluded


def validate(records):
    """Quarantine every occurrence of a duplicated ID rather than choosing a winner."""
    id_counts = Counter(str(r.get('complaint_id', '')).strip() for r in records)
    retained, quarantine = [], []
    for source_row, original in enumerate(records, start=1):
        row = {k: original.get(k) for k in FIELDS}
        reasons = []
        cid = str(row['complaint_id'] or '').strip()
        if not re.fullmatch(r'[0-9]+', cid):
            reasons.append('invalid_complaint_id')
        if id_counts[cid] > 1:
            reasons.append('duplicate_complaint_id')
        try:
            received = str(row['date_received'])
            parsed = datetime.fromisoformat(received.replace('Z', '+00:00'))
            if parsed.year != 2025:
                reasons.append('outside_2025')
            row['month'] = parsed.month
        except (ValueError, TypeError):
            reasons.append('invalid_date')
        if row['product'] != PRODUCT:
            reasons.append('wrong_product')
        if missing(row['company']):
            reasons.append('missing_company')
        if reasons:
            quarantine.append(dict(row, source_row=source_row, reasons=';'.join(reasons)))
            continue
        row['complaint_id'] = cid
        # Keep exact source company names for approval lookup; no implicit aliasing.
        row['issue'] = 'Unknown' if missing(row['issue']) else row['issue']
        row['sub_product'] = 'Unknown' if missing(row['sub_product']) else row['sub_product']
        retained.append(row)
    return retained, quarantine


def load_approvals(registry, decisions, registry_hash):
    approved = {}
    seen = set()
    for decision in decisions:
        company = decision['cfpb_company']
        if company in seen:
            raise ValueError(f'Duplicate review decision for {company}')
        seen.add(company)
        if decision['identity_decision'] != 'accepted':
            continue
        if decision['registry_snapshot_sha256'] != registry_hash:
            raise ValueError('Review decision refers to another registry snapshot')
        number = int(decision['registry_row_number_including_header'])
        if not 2 <= number <= len(registry) + 1:
            raise ValueError('Invalid registry source locator')
        entry = registry[number - 2]
        # Current reviewed decisions are legal-name matches only. Aliases need an explicit extension.
        if normalized(company) != normalized(entry['LEGAL NAME']):
            raise ValueError(f'Reviewed legal-name match disagrees with source: {company}')
        approved[company] = dict(decision, registry_legal_name=entry['LEGAL NAME'],
                                 activities=entry['MSB ACTIVITIES'], has_409='409' in entry['MSB ACTIVITIES'].split())
    return approved


def determine_peers(records, approvals):
    qualifying = Counter(r['company'] for r in records if r['sub_product'] in (DOMESTIC, INTERNATIONAL))
    return {name: dict(match, qualifying_2025_complaints=qualifying[name])
            for name, match in approvals.items() if match['has_409'] and qualifying[name] > 0}


def compare(records, peers, month, subproduct):
    """Pool three baseline months; select subproduct before constructing denominators."""
    if month not in range(4, 13) or subproduct not in VIEWS:
        raise ValueError('Select April-December and an approved view')
    current, baseline = Counter(), Counter()
    for row in records:
        if row['company'] not in peers or row['sub_product'] != subproduct:
            continue
        if row['month'] == month:
            current[row['issue']] += 1
        elif month - 3 <= row['month'] < month:
            baseline[row['issue']] += 1
    current_n, baseline_n = sum(current.values()), sum(baseline.values())
    results = []
    if current_n and baseline_n:
        for issue, count in current.items():
            if issue == 'Unknown' or count < 30:
                continue
            delta = 100 * (Fraction(count, current_n) - Fraction(baseline[issue], baseline_n))
            if delta > 0:
                results.append({'month': month, 'sub_product': subproduct, 'issue': issue,
                                'current_issue_count': count, 'current_denominator': current_n,
                                'baseline_issue_count': baseline[issue], 'baseline_denominator': baseline_n,
                                'current_share': float(Fraction(count, current_n)),
                                'baseline_share': float(Fraction(baseline[issue], baseline_n)),
                                'percentage_point_change': float(delta)})
    results.sort(key=lambda r: (-r['percentage_point_change'], r['issue']))
    return {'month': month, 'sub_product': subproduct, 'current_denominator': current_n,
            'baseline_denominator': baseline_n,
            'status': 'zero_denominator' if not current_n or not baseline_n else ('ranked' if results else 'no_qualifying_issue'),
            'rankings': results[:10]}


def write_csv(path, rows, fields):
    with path.open('w', encoding='utf-8', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)


def run(snapshot, output):
    manifest_path = snapshot / 'manifest.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    extract = snapshot / manifest['retained_file']
    if digest(extract) != manifest['retained_sha256']:
        raise ValueError('Complaint snapshot hash mismatch')
    with gzip.open(extract, 'rt', encoding='utf-8') as handle:
        records = [json.loads(line) for line in handle]
    if len(records) != manifest['rows']:
        raise ValueError('Snapshot row count mismatch')
    if any(set(r) != set(FIELDS) for r in records):
        raise ValueError('Unexpected retained fields')
    registry_path = ROOT / 'proposal/evidence/fincen-export-2026-10-31.tsv'
    decision_path = ROOT / 'proposal/evidence/candidate-review-decisions.csv'
    registry_hash = digest(registry_path)
    with registry_path.open(encoding='utf-8-sig', newline='') as handle:
        registry = list(csv.DictReader(handle, delimiter='\t'))
    with decision_path.open(encoding='utf-8', newline='') as handle:
        decisions = list(csv.DictReader(handle))
    approvals = load_approvals(registry, decisions, registry_hash)
    retained, quarantine = validate(records)
    peers = determine_peers(retained, approvals)
    index, registry_excluded = registry_candidates(registry)
    counts = Counter(r['company'] for r in retained)
    transfer_counts = Counter(r['company'] for r in retained if r['sub_product'] in (DOMESTIC, INTERNATIONAL))
    companies = []
    for name, count in sorted(counts.items()):
        candidates = sorted(index.get(normalized(name), set()))
        if name in peers:
            status = 'eligible_peer'
        elif name in approvals:
            status = 'no_activity_409' if not approvals[name]['has_409'] else 'no_qualifying_transfer'
        else:
            status = 'unreviewed_unique_candidate' if len(candidates) == 1 else ('ambiguous_candidates' if candidates else 'unmatched')
        companies.append({'company': name, 'complaints': count, 'qualifying_transfer_complaints': transfer_counts[name],
                          'status': status, 'candidate_registry_rows': ';'.join(map(str, candidates))})
    peer_records = [r for r in retained if r['company'] in peers]
    unresolved = [r for r in retained if r['company'] not in approvals]
    ineligible = [r for r in retained if r['company'] in approvals and r['company'] not in peers]
    included = [r for r in peer_records if r['sub_product'] in VIEWS]
    other = [r for r in peer_records if r['sub_product'] not in VIEWS]
    assert len(records) == len(quarantine) + len(retained)
    assert len(retained) == len(unresolved) + len(ineligible) + len(included) + len(other)
    assert len({r['complaint_id'] for r in peer_records}) == len(peer_records)
    analyses = [compare(retained, peers, month, view) for view in VIEWS for month in range(4, 13)]
    monthly = [{'month': month, 'sub_product': view,
                'complaints': sum(r['month'] == month and r['sub_product'] == view for r in peer_records)}
               for view in VIEWS for month in range(1, 13)]
    output.mkdir(parents=True, exist_ok=True)
    decision_hash = digest(decision_path)
    version = hashlib.sha256((manifest['retained_sha256'] + registry_hash + decision_hash).encode()).hexdigest()
    mapping_fields = ['cfpb_company', 'registry_legal_name', 'registry_row_number_including_header',
                      'registry_snapshot_sha256', 'activities', 'review_date', 'reviewer', 'identity_decision', 'rationale']
    write_csv(output / 'reviewed-mapping.csv', approvals.values(), mapping_fields)
    write_csv(output / 'frozen-peers.csv', [dict(p, membership_version=version) for p in peers.values()],
              mapping_fields + ['qualifying_2025_complaints', 'membership_version'])
    write_csv(output / 'company-dispositions.csv', companies,
              ['company', 'complaints', 'qualifying_transfer_complaints', 'status', 'candidate_registry_rows'])
    review_queue = []
    for company in companies:
        if company['company'] in approvals:
            continue
        for locator in company['candidate_registry_rows'].split(';'):
            if not locator:
                continue
            entry = registry[int(locator) - 2]
            review_queue.append(dict(company, registry_row=locator, registry_snapshot_sha256=registry_hash,
                                     registry_legal_name=entry['LEGAL NAME'], registry_dba_name=entry['DBA NAME'],
                                     activities=entry['MSB ACTIVITIES'], has_409='409' in entry['MSB ACTIVITIES'].split(),
                                     review_status='pending; not approved'))
    write_csv(output / 'additional-candidate-review.csv', review_queue,
              ['company', 'complaints', 'qualifying_transfer_complaints', 'status', 'registry_row',
               'registry_snapshot_sha256', 'registry_legal_name', 'registry_dba_name', 'activities', 'has_409', 'review_status'])
    write_csv(output / 'quarantine.csv', quarantine, list(FIELDS) + ['source_row', 'reasons'])
    write_csv(output / 'registry-exclusions.csv', registry_excluded, ['source_row', 'text', 'reason'])
    write_csv(output / 'monthly-coverage.csv', monthly, ['month', 'sub_product', 'complaints'])
    provenance_fields = ['registry_legal_name', 'registry_row_number_including_header', 'registry_snapshot_sha256', 'review_date', 'reviewer']
    write_csv(output / 'peer-complaints.csv',
              (dict(r, **{k: peers[r['company']][k] for k in provenance_fields}, membership_version=version) for r in included),
              list(FIELDS) + provenance_fields + ['membership_version'])
    rank_fields = ['month', 'sub_product', 'issue', 'current_issue_count', 'current_denominator',
                   'baseline_issue_count', 'baseline_denominator', 'current_share', 'baseline_share', 'percentage_point_change']
    write_csv(output / 'issue-rankings.csv', [r for a in analyses for r in a['rankings']], rank_fields)
    example = next((r for r in included if r['company'] == 'TClub Inc' and r['sub_product'] == INTERNATIONAL), included[0] if included else None)
    trace = None if example is None else {'complaint': example, 'reviewed_match': peers[example['company']], 'membership_version': version}
    profile = {
        'scope': 'Full filtered 2025 extract; frozen peer membership limited to reviewed identities. Unreviewed companies excluded, not silently accepted.',
        'python_version_tested': platform.python_version(), 'membership_version': version,
        'inputs': {'complaints': extract.relative_to(ROOT).as_posix(), 'complaints_sha256': digest(extract),
                   'manifest_sha256': digest(manifest_path), 'registry_sha256': registry_hash, 'review_decisions_sha256': decision_hash},
        'counts': {'input': len(records), 'quarantined': len(quarantine), 'retained': len(retained),
                   'unresolved_identity_excluded': len(unresolved), 'reviewed_but_ineligible_excluded': len(ineligible),
                   'eligible_peer_other_subproducts_excluded': len(other), 'included_across_three_views': len(included),
                   'unique_included_ids': len({r['complaint_id'] for r in included}),
                   'distinct_source_companies': len(counts), 'accepted_identity_matches': len(approvals), 'eligible_peers': len(peers)},
        'view_counts': dict(Counter(r['sub_product'] for r in included)),
        'registry_counts': {'parsed_rows': len(registry), 'complete_registration_rows': len(registry) - len(registry_excluded),
                            'incomplete_rows_excluded': len(registry_excluded)},
        'unknown_issues_retained': sum(r['issue'] == 'Unknown' for r in retained),
        'quarantine_reason_counts': dict(Counter(reason for r in quarantine for reason in r['reasons'].split(';'))),
        'company_status_counts': dict(Counter(c['status'] for c in companies)),
        'monthly_coverage': monthly, 'analyses': analyses, 'complaint_to_registry_trace': trace,
        'checks': {'input_reconciles': True, 'exclusions_reconcile': True, 'no_join_multiplication': True},
        'limitations': ['Registry snapshot does not establish 2025 registration status.',
                       'Complaint shares are not transaction failure rates.',
                       'New candidates require human review before inclusion in a later membership version.',
                       'TClub partner services do not authorize a Cybrid alias or complaint reassignment.',
                       'Oscar approved the measured milestone; later UI and source changes require their own verification.'],
    }
    (output / 'payment-data-profile.json').write_text(json.dumps(profile, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(profile['counts'], indent=2))
    return profile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', type=Path, default=ROOT / 'prototype/data/2026-11-21')
    parser.add_argument('--output', type=Path, default=ROOT / 'prototype/evidence')
    args = parser.parse_args()
    run(args.snapshot, args.output)


if __name__ == '__main__':
    main()
