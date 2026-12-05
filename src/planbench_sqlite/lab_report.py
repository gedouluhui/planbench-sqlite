"""Script-free multi-arm lab ledger; correctness outcomes, never a timing ranking."""
import json

from .report import CSS, _e, _track, difference_section


def _comparison_view(report, item):
    baseline = report['arms'][0]['arm']
    candidate = item['arm']
    comparable = item['status'] in ('equivalent', 'different')
    return {
        'status': item['status'],
        'comparison': report['comparison'],
        'baseline': baseline,
        'candidate': candidate,
        'difference': item['difference'],
        'equality': {
            'comparable': comparable,
            'equivalent': True if item['status'] == 'equivalent' else False if comparable else None,
            'schema_equal': baseline['columns'] == candidate['columns'] if comparable else None,
            'reason': item['reason'],
            'progress_ratio': None,
        },
    }


def render_lab_html(report):
    state = report.get('status', 'inconclusive')
    if state not in ('equivalent', 'different', 'inconclusive'):
        state = 'inconclusive'
    headings = {
        'equivalent': 'Every recipe preserves the answer.',
        'different': 'A recipe changes the answer.',
        'inconclusive': 'The lab needs a closer look.',
    }
    arms = report.get('arms', [])
    baseline = arms[0] if arms else None
    rows, cards = [], []
    for index, item in enumerate(arms[1:], 1):
        assert baseline is not None  # arms[1:] is non-empty, so a baseline exists
        anchor = 'arm-' + str(index)
        recipe = json.dumps(item.get('recipe'), ensure_ascii=False, sort_keys=True)
        rows.append('<tr><td><a href="#' + anchor + '">' + _e(item.get('id')) + '</a></td>'
                    '<td><code>' + _e(recipe) + '</code></td><td>' + _e(item.get('status')) + '</td>'
                    '<td>' + _e(item.get('execution')) + '</td><td>' + _e(item.get('arm', {}).get('row_count')) + '</td></tr>')
        detail = '<p class="error">' + _e(item['arm']['error']) + '</p>' if item.get('arm', {}).get('error') else ''
        detail += '<p class="muted">' + _e(item.get('reason')) + '</p>'
        detail += difference_section(_comparison_view(report, item))
        detail += '<div class="tracks">' + _track('Baseline', baseline['arm'], show_timing=False) + _track('Candidate', item['arm'], show_timing=False) + '</div>'
        cards.append('<details class="case-detail" id="' + anchor + '"><summary>' + _e(item.get('id')) + ' — ' + _e(item.get('status')) + '</summary>' + detail + '</details>')
    counts = report.get('counts', {})
    summary = ' · '.join(_e(counts.get(key, 0)) + ' ' + key for key in ('equivalent', 'different', 'inconclusive'))
    notes = ''.join('<li>' + _e(note) + '</li>' for note in report.get('notes', []))
    env, source = report.get('environment', {}), report.get('source', {})
    baseline_html = _track('Baseline', baseline['arm'], show_timing=False) if baseline else '<p class="muted">No baseline evidence.</p>'
    return '<!doctype html>\n<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'"><title>' + _e(report.get('title', 'PlanBench lab')) + ' · PlanBench lab</title><style>' + CSS + '</style></head><body><a class="skip" href="#main">Skip to results</a><header><a href="#main">PLANBENCH / Lab</a><span>ONE SNAPSHOT / FRESH CLONE PER ARM</span></header><main id="main"><div class="intro"><div class="eyebrow">' + _e(report.get('title')) + '</div><h1>' + headings[state] + '</h1><span class="status ' + state + '">' + state + '</span><p>' + summary + '</p><p>Every supplied index recipe is accounted for. No timing-based winner or index recommendation is selected.</p></div><div class="context"><span>Database <strong>' + _e(source.get('database')) + '</strong></span><span>SQLite <strong>' + _e(env.get('sqlite')) + '</strong></span><span>Comparison <strong>' + _e(report.get('comparison')) + '</strong></span><span>Parameters <strong>' + _e(report.get('parameter_count')) + '</strong></span><span>Snapshot <strong>' + _e(source.get('snapshot_bytes')) + ' B</strong></span></div><h2>Candidate ledger</h2><div class="table-scroll"><table class="suite-ledger"><thead><tr><th scope="col">Arm</th><th scope="col">Recipe</th><th scope="col">Outcome</th><th scope="col">Execution</th><th scope="col">Rows</th></tr></thead><tbody>' + ''.join(rows) + '</tbody></table></div><h2 style="margin-top:32px">Baseline evidence</h2>' + baseline_html + '<h2 style="margin-top:32px">Inspect every candidate</h2>' + ''.join(cards) + '<section class="evidence"><h2>Scope and limits</h2><p class="muted">Exact typed comparison only. A completed match covers this snapshot and these parameters, not every database. Plans and counters are diagnostic; wall time is not used to rank recipes.</p><ul class="muted">' + notes + '</ul></section></main><footer>Offline evidence only. Values and bound parameters omitted; SQL literals and identifiers remain visible.</footer></body></html>\n'
