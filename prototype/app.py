"""Run with: python -m streamlit run prototype/app.py"""
import calendar
import json
from pathlib import Path
import sys

# Streamlit also supports launching this file while the working directory is elsewhere.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pandas as pd
import streamlit as st
from prototype.pipeline import DOMESTIC, INTERNATIONAL, VIRTUAL, VIEWS
from prototype.review import (load_review, source_stamp, review_window, trace, csv_bytes,
                              SUPPORT_FIELDS, RANK_FIELDS)

st.set_page_config(page_title='Payment Complaint Review', page_icon='🔎', layout='wide')


@st.cache_data(show_spinner='Validating retained sources and building the reviewed peer set…')
def cached_review(stamp):
    return load_review()


st.title('Payment Complaint Review')
st.write('Choose recurring money-transfer issues for your monthly investigation agenda.')
st.caption('2025 complaints · registry snapshot October 31, 2026 · reviewed company membership')
try:
    data = cached_review(source_stamp())
except (OSError, ValueError, KeyError, AssertionError) as exc:
    st.error('The retained source data could not be validated. Restore the documented snapshots and review decisions before continuing.')
    with st.expander('Validation details'):
        st.code(str(exc))
    st.stop()

profile = data['profile']
with st.sidebar:
    st.header('Review selection')
    view = st.radio('Complaint view', VIEWS, key='view')
    month = st.selectbox('Review month', list(range(4, 13)), format_func=lambda m: calendar.month_name[m] + ' 2025', key='month')
    st.caption('Company membership stays fixed across every month and view.')
    st.write(f"**{len(data['peers'])} reviewed peers**")
    st.caption('Positive change · at least 30 current-month complaints per issue · up to 10 issues')

if view == VIRTUAL:
    st.info('Virtual currency is a separate reference view for the same reviewed peers. These complaints never enter money-transfer denominators.')
else:
    st.caption('Domestic and international transfers are analyzed separately. Wallet and other subproducts are excluded.')

analysis = next(a for a in profile['analyses'] if a['month'] == month and a['sub_product'] == view)
window = review_window(data, month, view)
rankings = analysis['rankings']
left, center, right = st.columns(3)
left.metric('Current-month complaints', f"{analysis['current_denominator']:,}")
center.metric('Three-month baseline complaints', f"{analysis['baseline_denominator']:,}")
right.metric('Qualifying issues', len(rankings))
st.caption(f"Baseline: {calendar.month_name[month - 3]}–{calendar.month_name[month - 1]} 2025, pooled. Unknown issues remain in denominators but are not ranked.")

st.subheader('Investigation priorities')
if analysis['status'] == 'zero_denominator':
    st.info('Comparison unavailable: the current month or baseline has no complaints in this view.')
elif not rankings:
    st.info('No issue qualifies for this month and view. The 30-complaint threshold has not been lowered.')
else:
    display = pd.DataFrame([{'Issue': r['issue'], 'Current issue count': r['current_issue_count'],
                             'Baseline issue count': r['baseline_issue_count'],
                             'Current share (%)': round(r['current_share'] * 100, 3),
                             'Baseline share (%)': round(r['baseline_share'] * 100, 3),
                             'Change (percentage points)': round(r['percentage_point_change'], 3)} for r in rankings])
    st.dataframe(display, hide_index=True, width='stretch')
st.download_button('Download ranked review list', csv_bytes(rankings, RANK_FIELDS),
                   file_name=f'review-{month:02d}-{VIEWS.index(view)}.csv', mime='text/csv', key='ranking_download')

st.subheader('Supporting complaints')
ranked_issues = [r['issue'] for r in rankings]
issues = ranked_issues + sorted({r['issue'] for r in window} - set(ranked_issues))
issue = st.selectbox('Issue to inspect', [None] + issues, format_func=lambda v: 'All issues (denominator evidence)' if v is None else v, key='issue')
support = review_window(data, month, view, issue)
if issue is not None:
    current_count = sum(r['period'] == 'Current month' for r in support)
    baseline_count = len(support) - current_count
    st.write(f'**{issue}:** {current_count:,} current-month complaints; {baseline_count:,} baseline complaints.')
    if analysis['current_denominator'] and analysis['baseline_denominator']:
        delta = 100 * (current_count / analysis['current_denominator'] - baseline_count / analysis['baseline_denominator'])
        st.caption(f"Calculation: 100 × ({current_count}/{analysis['current_denominator']} − {baseline_count}/{analysis['baseline_denominator']}) = {delta:.6f} percentage points. Selecting an issue does not change denominators.")
    if issue not in ranked_issues:
        st.caption('This issue is available for inspection but does not appear in the top qualifying review list.')

st.caption(f'{len(support):,} supporting records across the current month and baseline. The table previews up to 200; the download contains every matching record.')
st.dataframe(pd.DataFrame(support[:200], columns=['period', *SUPPORT_FIELDS[1:9]]), hide_index=True, width='stretch')
st.download_button('Download supporting complaints', csv_bytes(support, SUPPORT_FIELDS),
                   file_name=f'complaints-{month:02d}-{VIEWS.index(view)}.csv', mime='text/csv', key='support_download')
st.caption('Exports include complaint IDs, registry source locators, and review provenance. Formula-like text is escaped for spreadsheet safety.')

if support:
    selected_id = st.selectbox('Complaint to trace', [r['complaint_id'] for r in support], key='complaint')
    evidence = trace(data, selected_id)
    with st.expander('Trace selected complaint from source to result', expanded=False):
        st.write('**1. Retained CFPB source record**')
        st.json(evidence['source_complaint'])
        st.write('**2. Validation**')
        st.write(evidence['validation'])
        st.json(evidence['validated_complaint'])
        st.write('**3. Reviewed registry match and frozen membership**')
        st.json(evidence['reviewed_match'])
        st.json(evidence['registry_record'])
        row = next(r for r in support if r['complaint_id'] == selected_id)
        st.write(f"**4. Aggregation and export:** this record contributes once to the {row['period'].lower()} denominator in {view}. Its issue is {row['issue']}. It is included in the supporting-complaints download above.")
        st.caption('The registry row number identifies a record in this hashed snapshot, not a permanent business identifier.')
        st.download_button('Download complaint trace', json.dumps(evidence, indent=2),
                           file_name=f'trace-{selected_id}.json', mime='application/json', key='trace_download')

with st.expander('Peer membership, exclusions, and source provenance'):
    st.write('**Reviewed peers**')
    st.dataframe(pd.DataFrame(data['peers'])[['cfpb_company', 'qualifying_2025_complaints', 'registry_legal_name', 'registry_row_number_including_header']], hide_index=True, width='stretch')
    st.write('**Reconciled counts**')
    st.json(profile['counts'])
    excluded = [r for r in data['companies'] if r['status'] != 'eligible_peer']
    st.dataframe(pd.DataFrame(excluded), hide_index=True, width='stretch')
    st.download_button('Download company exclusions', csv_bytes(excluded, ['company', 'complaints', 'qualifying_transfer_complaints', 'status', 'candidate_registry_rows']),
                       file_name='company-exclusions.csv', mime='text/csv', key='exclusions_download')
    st.write('**Monthly coverage**')
    st.dataframe(pd.DataFrame([r for r in profile['monthly_coverage'] if r['sub_product'] == view]), hide_index=True, width='stretch')
    st.json(profile['inputs'])
    st.caption('Membership version: ' + profile['membership_version'])
    st.write('[CFPB complaint database](https://www.consumerfinance.gov/data-research/consumer-complaints/) · [FinCEN registry](https://msb.fincen.gov/)')

st.caption('Complaints are allegations, not verified findings or transaction failure rates. Registry registration is not endorsement or proof of 2025 registration status. The current cohort is heavily influenced by Block; unresolved company matches remain excluded.')
