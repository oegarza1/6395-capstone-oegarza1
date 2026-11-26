"""Source-backed review data, complaint traces, and spreadsheet-safe exports."""
import csv
from datetime import datetime
import gzip
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from prototype.pipeline import ROOT, FIELDS, VIEWS, digest, run

SNAPSHOT = ROOT / 'prototype/data/2026-11-21'
REGISTRY = ROOT / 'proposal/evidence/fincen-export-2026-10-31.tsv'
DECISIONS = ROOT / 'proposal/evidence/candidate-review-decisions.csv'


def source_stamp():
    return tuple(digest(p) for p in (SNAPSHOT / 'manifest.json', SNAPSHOT / 'complaints.jsonl.gz', REGISTRY, DECISIONS))


def load_review():
    """Rebuild from retained sources without modifying committed evidence."""
    with TemporaryDirectory(prefix='payment-review-') as directory:
        output = Path(directory)
        profile = run(SNAPSHOT, output)
        def read(name):
            with (output / name).open(encoding='utf-8', newline='') as handle:
                return list(csv.DictReader(handle))
        result = {'profile': profile, 'complaints': read('peer-complaints.csv'),
                  'peers': read('frozen-peers.csv'), 'companies': read('company-dispositions.csv'),
                  'quarantine': read('quarantine.csv')}
    for row in result['complaints']:
        row['month'] = datetime.fromisoformat(row['date_received'].replace('Z', '+00:00')).month
    with gzip.open(SNAPSHOT / 'complaints.jsonl.gz', 'rt', encoding='utf-8') as handle:
        result['raw'] = {r['complaint_id']: r for r in map(json.loads, handle)}
    with REGISTRY.open(encoding='utf-8-sig', newline='') as handle:
        result['registry'] = list(csv.DictReader(handle, delimiter='\t'))
    return result


def review_window(data, month, view, issue=None):
    if month not in range(4, 13) or view not in VIEWS:
        raise ValueError('Unsupported month or view')
    return [dict(r, period='Current month' if r['month'] == month else 'Baseline')
            for r in data['complaints'] if r['sub_product'] == view and month - 3 <= r['month'] <= month
            and (issue is None or r['issue'] == issue)]


def trace(data, complaint_id):
    row = next(r for r in data['complaints'] if r['complaint_id'] == complaint_id)
    peer = next(p for p in data['peers'] if p['cfpb_company'] == row['company'])
    number = int(peer['registry_row_number_including_header'])
    return {'source_complaint': data['raw'][complaint_id], 'validated_complaint': {k: row[k] for k in FIELDS},
            'validation': 'Retained: unique ID, valid 2025 date, expected product, company present.',
            'reviewed_match': peer, 'registry_record': data['registry'][number - 2],
            'complaint_snapshot_sha256': data['profile']['inputs']['complaints_sha256'],
            'registry_snapshot_sha256': peer['registry_snapshot_sha256'],
            'registry_row_including_header': number,
            'membership_version': data['profile']['membership_version']}


def safe_cell(value):
    """Escape formula-like source strings for spreadsheet users; preserve displayed source values."""
    text = str(value) if value is not None else ''
    return "'" + text if text.lstrip().startswith(('=', '+', '-', '@')) or text.startswith(('\t', '\r', '\n')) else text


def csv_bytes(rows, fields):
    buffer = io.StringIO(newline='')
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction='ignore')
    writer.writeheader()
    writer.writerows({k: safe_cell(r.get(k, '')) for k in fields} for r in rows)
    return buffer.getvalue().encode('utf-8-sig')


SUPPORT_FIELDS = ['period', *FIELDS, 'registry_legal_name', 'registry_row_number_including_header',
                  'registry_snapshot_sha256', 'review_date', 'reviewer', 'membership_version']
RANK_FIELDS = ['month', 'sub_product', 'issue', 'current_issue_count', 'current_denominator',
               'baseline_issue_count', 'baseline_denominator', 'current_share', 'baseline_share', 'percentage_point_change']
