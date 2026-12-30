"""
generate_dashboard.py

Converts the output of risk_graph.invoke() into an interactive HTML dashboard.

Usage:
    from generate_dashboard import generate_dashboard_html

    output = risk_graph.invoke(input={'pdf_path': 'contract.pdf'})
    html = generate_dashboard_html(output)
    # When that state includes pdf_path, the call also writes
    # ``<contract-name>.score-audit.jsonl`` next to the contract. The HTML
    # header shows the playbook version, scorer version, and golden-set
    # manifest hash from that record. The audit file itself stays out of the
    # page, so the page security hash stays the same.

    # Save to file:
    with open('dashboard.html', 'w') as f:
        f.write(html)

    # Or render in Streamlit:
    import streamlit.components.v1 as components
    components.html(html, height=2400, scrolling=True)
"""

import hashlib
import html
import json
import os
import re
from datetime import UTC, datetime, timedelta

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl
    _fcntl = None  # type: ignore[assignment]

try:
    import msvcrt as _msvcrt
except ImportError:
    _msvcrt = None  # type: ignore[assignment]

# --- Tolerant parsing helpers -------------------------------------------------
# Real Mixtral/Mistral output deviates from the prompt's bullet+**bold** template:
# it emits numbered lists, drops bold markers, and adds prose qualifiers. These
# helpers extract fields tolerantly so a single format slip doesn't collapse the
# whole parse into one fallback blob.

# Field label/value separator. Accepts a colon or any dash the LLM might use,
# including the en dash (U+2013) and em dash (U+2014) it often substitutes.
_SEP = r'[:\-\u2013\u2014]'


def _split_blocks(text, anchor_label):
    """Split text before each occurrence of an anchor field label.

    Tolerates an optional leading bullet ('-'/'*'), numbered prefix ('1.'/'2)'),
    and optional '**bold**' around the label, followed by ':' or a dash.
    """
    lab = anchor_label.replace(' ', r'\s+')
    return re.split(
        r'\n(?=\s*(?:[-*]|\d+[.)])?\s*(?:\*\*)?\s*' + lab + r'\s*(?:\*\*)?\s*' + _SEP + r')',
        text,
    )


# Field labels that mark the start of the NEXT field (used as stop-points when
# capturing a multi-line value). Kept broad on purpose.
_STOP_LABELS = [
    'Clause Type', 'Extracted Clause', 'Summary', 'Risk Type', 'Clause Reference',
    'Risk Level', 'Likelihood', 'Potential Consequence', 'Clause',
    'Recommended Action', 'Priority', 'Category',
]


def _field(label, block, multiline=False):
    """Extract a labeled field value from a block.

    Tolerant of optional bullet/number prefix, optional '**bold**' around the
    label, and ':' or '-' as the separator. When ``multiline`` is True, captures
    until the next recognized field label (or end of block).
    """
    lab = label.replace(' ', r'\s+')
    head = r'(?:[-*]|\d+[.)])?\s*(?:\*\*)?\s*' + lab + r'\s*(?:\*\*)?\s*' + _SEP + r'\s*\[?'
    if multiline:
        stops = '|'.join(
            r'(?:[-*]|\d+[.)])?\s*(?:\*\*)?\s*' + s.replace(' ', r'\s+') + r'\s*(?:\*\*)?\s*' + _SEP
            for s in _STOP_LABELS
        )
        m = re.search(head + r'(.*?)(?=\n\s*(?:' + stops + r')|\Z)', block, re.S)
    else:
        m = re.search(head + r'(.*?)\]?\s*$', block, re.M)
    if not m:
        return None
    return m.group(1).strip().strip('[]').rstrip('-* \n').strip()


# Synonym vocabularies for canonicalizing free-text risk levels / likelihoods.
# Real LLM output phrases these many ways; matching on whole words (see
# _has_word) avoids substring traps like 'insignificant' containing
# 'significant', or 'improbable' containing 'probable'.
_LEVEL_HIGH = ('critical', 'severe', 'very high', 'high', 'extreme',
               'significant', 'substantial', 'major', 'serious', 'grave', 'elevated')
_LEVEL_LOW = ('very low', 'low', 'minor', 'negligible', 'minimal', 'immaterial',
              'trivial', 'nominal', 'insignificant', 'slight')
_LEVEL_MEDIUM = ('medium', 'moderate', 'average', 'intermediate')

_LIKE_UNLIKELY = ('unlikely', 'rare', 'improbable', 'seldom', 'remote', 'doubtful')
_LIKE_LIKELY = ('likely', 'probable', 'certain', 'frequent', 'expected',
                'anticipated', 'foreseeable', 'foreseen', 'often')
_LIKE_POSSIBLE = ('possible', 'occasional', 'conceivable', 'sometimes')

# Prefixes that cancel the positive stem that follows. 'not a' is its own prefix
# so 'not a significant' is removed whole. Longest phrases are matched first.
# 'unlikely' is not in this list: it is a real low-likelihood word, not a
# negated 'likely'. 'no material risk' is stripped so it cannot raise severity
# even though 'material' itself is not a high-severity stem.
_NEGATION_PREFIXES = ('not a', 'not', 'no', 'non', 'less', 'never', 'without')
_NEGATION_EXTRAS = ('no material risk', 'not a material risk')


def _build_negated_phrases():
    """Every negated form of a positive likelihood or severity stem."""
    stems = tuple(dict.fromkeys((*_LEVEL_HIGH, *_LIKE_LIKELY)))
    phrases = {f'{prefix} {stem}' for stem in stems for prefix in _NEGATION_PREFIXES}
    phrases.update(_NEGATION_EXTRAS)
    return tuple(sorted(phrases, key=len, reverse=True))


_NEGATED_PHRASES = _build_negated_phrases()
_NEGATED_RES = tuple(re.compile(r'\b' + re.escape(phrase) + r'\b') for phrase in _NEGATED_PHRASES)


def _has_word(text, words):
    """True if any of ``words`` appears as a whole word in ``text``."""
    return any(re.search(r'\b' + re.escape(w) + r'\b', text) for w in words)


def _scoring_text(value):
    """Lowercase ``value``, flatten separators, and drop negated phrases.

    Hyphens and dashes become spaces, and repeated whitespace collapses, so
    'not-likely' and 'not  likely' are the same phrase as 'not likely'. What
    remains is what likelihood and severity are scored from: the same result as
    the clause with those phrases deleted. The word 'unlikely' is kept, so a
    sentence that says it is still Unlikely.
    """
    cleaned = value.lower()
    cleaned = re.sub(r'[\u2010-\u2015\-]+', ' ', cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    # 'un-likely' flattens to 'un likely'. Join it back into the low-likelihood
    # word so the later 'likely' check cannot read it as Likely.
    cleaned = re.sub(r'\bun likely\b', 'unlikely', cleaned)
    for pattern in _NEGATED_RES:
        cleaned = pattern.sub(' ', cleaned)
    return cleaned


def _canon_level(value, default='Medium'):
    """Normalize a risk level / impact to one of High / Medium / Low."""
    if not value:
        return default
    s = _scoring_text(value)
    # Low first so negations like 'insignificant' or 'very low' win over the
    # High/Medium tokens they contain.
    if _has_word(s, _LEVEL_LOW):
        return 'Low'
    if _has_word(s, _LEVEL_HIGH):
        return 'High'
    if _has_word(s, _LEVEL_MEDIUM):
        return 'Medium'
    return default


def _canon_likelihood(value, default='Possible'):
    """Normalize a likelihood to one of Unlikely / Possible / Likely."""
    if not value:
        return default
    # 'unlikely' contains 'likely' — check the negatives first, after negated
    # phrases have been removed so a leftover positive stem cannot win.
    s = _scoring_text(value)
    if _has_word(s, _LIKE_UNLIKELY):
        return 'Unlikely'
    if _has_word(s, _LIKE_LIKELY):
        return 'Likely'
    if _has_word(s, _LIKE_POSSIBLE):
        return 'Possible'
    return default


# --- Shared derivations (used by both the markdown parsers and the JSON path) -

# ISO 31000 / IEC 31010 style risk matrix. Rows are the consequence/impact
# level, columns are the likelihood; each cell is the 0-10 risk score used across
# the dashboard. Encoding it as an explicit, documented table (instead of an
# ad-hoc multiplier) keeps the scoring auditable and defensible, per ISO 31000's
# emphasis on a documented likelihood x consequence method.
RISK_MATRIX = {
    'High':   {'Unlikely': 6, 'Possible': 8, 'Likely': 9},
    'Medium': {'Unlikely': 4, 'Possible': 5, 'Likely': 6},
    'Low':    {'Unlikely': 2, 'Possible': 3, 'Likely': 3},
}

# Relative weight of each severity band, used to prioritize the most severe risks
# in the weighted index and the "top risks" selection.
RISK_LEVEL_WEIGHTS = {'High': 3, 'Medium': 2, 'Low': 1}


def _score_for(level, likelihood):
    """0-10 risk score from the documented likelihood x consequence matrix."""
    row = RISK_MATRIX.get(level, RISK_MATRIX['Medium'])
    return row.get(likelihood, row['Possible'])


def _priority_for(level):
    return {'High': 'Urgent', 'Medium': 'High', 'Low': 'Medium'}.get(level, 'Medium')


def _category_for(action_text):
    t = (action_text or '').lower()
    if any(w in t for w in ('negotiate', 'increase', 'reduce', 'remove cap')):
        return 'Negotiation'
    if any(w in t for w in ('compliance', 'audit', 'gdpr', 'insurance')):
        return 'Compliance'
    if any(w in t for w in ('monitor', 'track', 'review period')):
        return 'Monitoring'
    return 'Legal Review'


def _impact_for(text):
    t = (text or '').lower()
    if any(w in t for w in ('liability', 'indemnif', 'data breach', 'gdpr', 'penalty')):
        return 'High'
    if any(w in t for w in ('confidential', 'force majeure', 'minor')):
        return 'Low'
    return 'Medium'


def _pick_ci(d, *keys, default=''):
    """Case-/separator-insensitive lookup over a dict's keys."""
    norm = {k.lower().replace('_', '').replace(' ', ''): v for k, v in d.items()}
    for k in keys:
        v = norm.get(k)
        if v not in (None, ''):
            return v
    return default


def parse_key_clauses(raw_markdown):
    """Parse LLM markdown output for key clauses into structured dicts."""
    clauses = []
    blocks = _split_blocks(raw_markdown, 'Clause Type')
    for block in blocks:
        clause = {
            'id': '',  # assigned sequentially over surviving clauses below
            'clauseType': 'General',
            'section': '',
            'extractedClause': '',
            'summary': '',
            'riskImpact': 'Medium'
        }
        clause['clauseType'] = _field('Clause Type', block) or 'General'
        clause['extractedClause'] = _field('Extracted Clause', block, multiline=True) or ''
        clause['summary'] = _field('Summary', block, multiline=True) or ''

        # Pull a section/article identifier from the clause text if present.
        # Require a leading digit so field labels like "Clause Type" aren't
        # matched. Recognizes '§ 8.1', abbreviations ('Sec.', 'Art.'), and
        # schedule/exhibit/appendix references in addition to the long forms.
        sec = re.search(
            r'(?:§\s*\d[\dA-Za-z.]*'
            r'|\b(?:Sections?|Secs?\.?|Articles?|Arts?\.?|Clauses?'
            r'|Schedules?|Exhibits?|Appendix|Appendices)\s+\d[\dA-Za-z.]*)',
            block,
        )
        if sec:
            clause['section'] = sec.group(0).rstrip('.')

        # Infer risk impact from keywords
        clause['riskImpact'] = _impact_for(clause['extractedClause'] + ' ' + clause['summary'])

        if clause['extractedClause'] or clause['summary']:
            clause['id'] = f'KC-{len(clauses) + 1:03d}'
            clauses.append(clause)

    if not clauses and raw_markdown.strip():
        clauses.append({
            'id': 'KC-001',
            'clauseType': 'General',
            'section': '',
            'extractedClause': raw_markdown[:500],
            'summary': 'Auto-extracted clause content',
            'riskImpact': 'Medium'
        })
    return clauses


def parse_risk_assessment(raw_text):
    """Parse LLM risk assessment report into structured dicts."""
    risks = []
    blocks = _split_blocks(raw_text, 'Risk Type')
    for block in blocks:
        risk = {
            'riskType': 'General',
            'clauseReference': '',
            'riskLevel': 'Medium',
            'likelihood': 'Possible',
            'potentialConsequence': '',
            'score': 5
        }
        risk['riskType'] = _field('Risk Type', block) or 'General'
        risk['clauseReference'] = _field('Clause Reference', block) or ''
        # Normalize so the numeric score AND the HTML's level/likelihood filters agree.
        risk['riskLevel'] = _canon_level(_field('Risk Level', block))
        risk['likelihood'] = _canon_likelihood(_field('Likelihood', block))
        risk['potentialConsequence'] = _field('Potential Consequence', block, multiline=True) or ''
        risk['score'] = _score_for(risk['riskLevel'], risk['likelihood'])

        if risk['potentialConsequence'] or risk['clauseReference']:
            risks.append(risk)

    if not risks and raw_text.strip():
        risks.append({
            'riskType': 'General',
            'clauseReference': 'See full report',
            'riskLevel': 'Medium',
            'likelihood': 'Possible',
            'potentialConsequence': raw_text[:300],
            'score': 5
        })
    return risks


def parse_recommended_actions(raw_text):
    """Parse LLM recommended actions into structured dicts."""
    actions = []
    blocks = _split_blocks(raw_text, 'Clause')
    for block in blocks:
        action = {
            'clause': '',
            'riskLevel': 'Medium',
            'action': '',
            'priority': 'Medium',
            'category': 'Legal Review'
        }
        action['clause'] = _field('Clause', block) or ''
        action['riskLevel'] = _canon_level(_field('Risk Level', block))
        action['action'] = _field('Recommended Action', block, multiline=True) or ''

        action['priority'] = _priority_for(action['riskLevel'])
        action['category'] = _category_for(action['action'])

        if action['clause'] or action['action']:
            actions.append(action)

    if not actions and raw_text.strip():
        actions.append({
            'clause': 'General',
            'riskLevel': 'Medium',
            'action': raw_text[:300],
            'priority': 'Medium',
            'category': 'Legal Review'
        })
    return actions


# --- Structured (JSON) path -------------------------------------------------
# When the pipeline nodes emit structured lists (preferred), consume them
# directly and skip the brittle markdown parsing. Each normalizer is tolerant of
# LLM key casing / synonyms and reuses the same canonicalizers as the parsers,
# so the dashboard shape is identical regardless of which path produced it.

def _clauses_from_data(items):
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        extracted = str(_pick_ci(it, 'extractedclause', 'clause', 'text', default=''))
        summary = str(_pick_ci(it, 'summary', 'description', default=''))
        raw_impact = _pick_ci(it, 'riskimpact', 'impact', 'risklevel', 'severity', default='')
        impact = _canon_level(raw_impact) if raw_impact else _impact_for(extracted + ' ' + summary)
        if extracted or summary:
            out.append({
                'id': f'KC-{len(out) + 1:03d}',
                'clauseType': str(_pick_ci(it, 'clausetype', 'type', default='General')) or 'General',
                'section': str(_pick_ci(it, 'section', 'reference', default='')),
                'extractedClause': extracted,
                'summary': summary,
                'riskImpact': impact,
            })
    return out


def _risks_from_data(items):
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        ref = str(_pick_ci(it, 'clausereference', 'reference', 'clause', default=''))
        conseq = str(_pick_ci(it, 'potentialconsequence', 'consequence', 'impact', default=''))
        level = _canon_level(_pick_ci(it, 'risklevel', 'level', 'severity', default=''))
        like = _canon_likelihood(_pick_ci(it, 'likelihood', 'probability', default=''))
        if conseq or ref:
            out.append({
                'riskType': str(_pick_ci(it, 'risktype', 'type', 'category', default='General')) or 'General',
                'clauseReference': ref,
                'riskLevel': level,
                'likelihood': like,
                'potentialConsequence': conseq,
                'score': _score_for(level, like),
            })
    return out


def _actions_from_data(items):
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        clause = str(_pick_ci(it, 'clause', 'clausereference', 'reference', default=''))
        action = str(_pick_ci(it, 'recommendedaction', 'action', 'recommendation', default=''))
        level = _canon_level(_pick_ci(it, 'risklevel', 'level', 'severity', default=''))
        if clause or action:
            out.append({
                'clause': clause,
                'riskLevel': level,
                'action': action,
                'priority': str(_pick_ci(it, 'priority', default='')) or _priority_for(level),
                'category': str(_pick_ci(it, 'category', default='')) or _category_for(action),
            })
    return out


def _structured_list(state, *keys):
    """Return the first state value under keys that is a non-empty list, else None."""
    for k in keys:
        v = state.get(k)
        if isinstance(v, list) and v:
            return v
    return None


def _norm_key(*parts):
    """Whitespace-collapsed, lowercased join used to detect duplicate entries."""
    return '\u0001'.join(
        re.sub(r'\s+', ' ', str(p if p is not None else '')).strip().lower()
        for p in parts
    )


def _dedupe(items, keyfn):
    """Drop later items whose key repeats an earlier one, preserving order."""
    seen = set()
    out = []
    for it in items:
        k = keyfn(it)
        if k in seen:
            continue
        seen.add(k)
        out.append(it)
    return out


def _dedupe_risks_by_highest_score(risks):
    """Collapse repeated risks, keeping the highest-severity assessment."""
    indexes = {}
    out = []
    for risk in risks:
        key = _norm_key(risk['riskType'], risk['clauseReference'], risk['potentialConsequence'])
        rank = (risk.get('score', 0), RISK_LEVEL_WEIGHTS.get(risk.get('riskLevel'), 1))
        if key in indexes:
            existing = out[indexes[key]]
            existing_rank = (
                existing.get('score', 0),
                RISK_LEVEL_WEIGHTS.get(existing.get('riskLevel'), 1),
            )
            if rank > existing_rank:
                out[indexes[key]] = risk
            continue
        indexes[key] = len(out)
        out.append(risk)
    return out


def compute_risk_score(risks):
    """Compute overall 0-10 risk score from parsed risks (flat mean)."""
    if not risks:
        return 0
    return round(sum(r['score'] for r in risks) / len(risks), 1)


def compute_weighted_risk_score(risks):
    """Severity-weighted 0-10 index that emphasizes the most severe risks.

    Unlike the flat mean (:func:`compute_risk_score`), each risk contributes in
    proportion to its severity band (High=3, Medium=2, Low=1), so a handful of
    catastrophic risks are not diluted by many minor ones. This reflects
    ISO 31000's prioritization intent, where worst-case exposure drives
    treatment decisions.
    """
    if not risks:
        return 0
    acc = 0.0
    total_w = 0
    for r in risks:
        w = RISK_LEVEL_WEIGHTS.get(r.get('riskLevel'), 1)
        acc += r.get('score', 0) * w
        total_w += w
    return round(acc / total_w, 1) if total_w else 0


def top_risks(risks, n=3):
    """Return the ``n`` highest-priority risks, by score then severity weight."""
    ordered = sorted(
        risks,
        key=lambda r: (r.get('score', 0), RISK_LEVEL_WEIGHTS.get(r.get('riskLevel'), 1)),
        reverse=True,
    )
    return ordered[:n]


# --- Configurable playbook (deterministic) ----------------------------------
# A playbook encodes the firm's standard position per clause type: preferred
# wording, an acceptable fallback, and a walk-away trigger, plus whether the
# clause must always escalate. It is versioned data under ``playbooks/<type>.json``
# so scoring reflects your standard rather than a generic template.

_BUILTIN_PLAYBOOK = {'version': 'builtin', 'entries': []}

# Action bands from a 0-10 score, highest threshold first (ISO 31000 style:
# accept / negotiate to fallback / escalate / walk away).
_BANDS = ((9, 'Walk'), (7, 'Escalate'), (4, 'Negotiate'), (0, 'Accept'))


def load_playbook(contract_type='default'):
    """Load ``playbooks/<contract_type>.json``, falling back to default then builtin.

    Always returns a dict with a ``version`` and an ``entries`` list; never raises.
    """
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'playbooks')
    seen = []
    for name in (contract_type, 'default'):
        if name in seen:
            continue
        seen.append(name)
        path = os.path.join(base, f'{name}.json')
        if os.path.isfile(path):
            try:
                with open(path, encoding='utf-8') as f:
                    pb = json.load(f)
                if isinstance(pb, dict) and isinstance(pb.get('entries'), list):
                    pb.setdefault('version', 'unversioned')
                    return pb
            except (OSError, ValueError):
                continue
    return dict(_BUILTIN_PLAYBOOK)


def match_playbook_entry(risk, playbook):
    """Return the first playbook entry whose matchers appear in the risk, else None."""
    hay = (str(risk.get('riskType', '')) + ' ' + str(risk.get('clauseReference', ''))).lower()
    for entry in playbook.get('entries', []):
        matchers = entry.get('match', [])
        if isinstance(matchers, str):
            matchers = [matchers]
        if any(str(m).lower() in hay for m in matchers if str(m).strip()):
            return entry
    return None


def _band_for(score, mandatory_escalation=False):
    """Map a 0-10 risk score to an action band; escalate at minimum when required."""
    band = 'Accept'
    for threshold, name in _BANDS:
        if score >= threshold:
            band = name
            break
    if mandatory_escalation and band in ('Accept', 'Negotiate'):
        return 'Escalate'
    return band


def _apply_playbook(risks, playbook):
    """Enrich each risk with its playbook reference, action band, and escalation flag."""
    version = playbook.get('version', 'builtin')
    for r in risks:
        entry = match_playbook_entry(r, playbook)
        mandatory = bool(entry.get('mandatoryEscalation', False)) if entry else False
        r['mandatoryEscalation'] = mandatory
        r['band'] = _band_for(r.get('score', 0), mandatory)
        r['playbookRef'] = (
            {'id': entry.get('id', ''), 'version': version} if entry else None
        )
    return risks


# --- Reasoning + source citation (deterministic) ----------------------------

def _verify_citation(quote, source_text):
    """True if ``quote`` appears in ``source_text`` (whitespace- and case-insensitive)."""
    if not quote or not source_text:
        return False
    q = re.sub(r'\s+', ' ', str(quote)).strip().lower()
    s = re.sub(r'\s+', ' ', str(source_text)).strip().lower()
    return bool(q) and q in s


def _reference_contains_exact_token(reference, token):
    """True when ``token`` appears in ``reference`` as a complete normalized token."""
    ref = re.sub(r'\s+', ' ', str(reference)).strip().lower()
    tok = re.sub(r'\s+', ' ', str(token)).strip().lower()
    if not ref or not tok:
        return False
    pattern = rf'(?<![a-z0-9.]){re.escape(tok)}(?![a-z0-9.])'
    return re.search(pattern, ref) is not None


def _find_source_clause(risk, clauses):
    """Best-effort match of a risk to the clause it references (by section, then type)."""
    ref = str(risk.get('clauseReference', '')).lower()
    if not ref:
        return None
    for c in clauses:
        sec = c.get('section', '')
        if _reference_contains_exact_token(ref, sec):
            return c
    for c in clauses:
        ct = c.get('clauseType', '')
        if _reference_contains_exact_token(ref, ct):
            return c
    return None


def _attach_reasoning(risks, clauses):
    """Add a deterministic rationale and a verified source citation to each risk.

    Call after :func:`_apply_playbook` so the rationale can reference the band.
    """
    for r in risks:
        pb = r.get('playbookRef') or {}
        pb_note = f" {r.get('band', '')} per playbook '{pb['id']}'." if pb.get('id') else f" {r.get('band', '')}."
        r['rationale'] = (
            f"{r.get('riskLevel', 'Medium')} severity, {r.get('likelihood', 'Possible')} likelihood "
            f"(score {r.get('score', 0)}/10).{pb_note}"
        )
        src = _find_source_clause(r, clauses)
        if src and src.get('extractedClause'):
            quote = str(src['extractedClause'])[:200]
            r['citations'] = [{
                'clauseId': src.get('id', ''),
                'clauseReference': r.get('clauseReference', ''),
                'quote': quote,
                'verified': _verify_citation(quote, src['extractedClause']),
            }]
        else:
            r['citations'] = []
    return risks


# --- Reliability: deterministic confidence + human-review (abstention) --------
# Production risk tooling must say how much to trust each score and when to defer
# to a human (design doc Section 10; EU AI Act / NIST human-oversight, Section 11).
# These signals are fully deterministic (no model): they read observable facts
# about each already-enriched risk -- whether its citation was verified, whether
# a source clause and playbook entry were found, and whether required fields are
# present -- so the same input always yields the same confidence and review flag.

# (penalty, reason) applied when a given signal is missing/weak. Weights sum to
# 1.30 so that a risk failing every check floors at 0.0 confidence.
_CONF_NO_CITATION = (0.30, 'no source citation')
_CONF_CITATION_UNVERIFIED = (0.25, 'citation not verified against clause text')
_CONF_NO_SOURCE_CLAUSE = (0.25, 'no matching source clause')
_CONF_OUT_OF_PLAYBOOK = (0.20, 'clause type not covered by playbook')
_CONF_NO_CONSEQUENCE = (0.15, 'missing potential consequence')
_CONF_NO_REFERENCE = (0.15, 'missing clause reference')


def _confidence_level(score):
    """Bucket a 0-1 confidence score into High / Medium / Low."""
    if score >= 0.75:
        return 'High'
    if score >= 0.5:
        return 'Medium'
    return 'Low'


def assess_risk_confidence(risk, source_clause, playbook_entry):
    """Return a deterministic confidence assessment for a single risk.

    Args:
        risk: an enriched risk dict (after playbook + reasoning passes).
        source_clause: the clause matched by :func:`_find_source_clause`, or None.
        playbook_entry: the entry matched by :func:`match_playbook_entry`, or None.

    Returns a dict ``{'score', 'level', 'reviewRequired', 'reasons'}`` where score
    is in [0, 1]. ``reviewRequired`` is True when confidence is low, the risk is
    unlinked/out-of-playbook, or the playbook mandates escalation -- i.e. the tool
    abstains to human review rather than presenting an untrustworthy verdict.
    """
    score = 1.0
    reasons = []
    cites = risk.get('citations') or []
    if not cites:
        score -= _CONF_NO_CITATION[0]
        reasons.append(_CONF_NO_CITATION[1])
    elif not any(c.get('verified') for c in cites):
        score -= _CONF_CITATION_UNVERIFIED[0]
        reasons.append(_CONF_CITATION_UNVERIFIED[1])
    if source_clause is None:
        score -= _CONF_NO_SOURCE_CLAUSE[0]
        reasons.append(_CONF_NO_SOURCE_CLAUSE[1])
    if playbook_entry is None:
        score -= _CONF_OUT_OF_PLAYBOOK[0]
        reasons.append(_CONF_OUT_OF_PLAYBOOK[1])
    if not str(risk.get('potentialConsequence', '')).strip():
        score -= _CONF_NO_CONSEQUENCE[0]
        reasons.append(_CONF_NO_CONSEQUENCE[1])
    if not str(risk.get('clauseReference', '')).strip():
        score -= _CONF_NO_REFERENCE[0]
        reasons.append(_CONF_NO_REFERENCE[1])
    score = round(max(0.0, min(1.0, score)), 2)

    review = (
        score < 0.5
        or source_clause is None
        or playbook_entry is None
        or bool(risk.get('mandatoryEscalation'))
    )
    if risk.get('mandatoryEscalation'):
        reasons.append('mandatory escalation - human sign-off required')
    return {
        'score': score,
        'level': _confidence_level(score),
        'reviewRequired': review,
        'reasons': reasons,
    }


# Optional post-hoc calibration. A calibrator is a JSON file produced by
# ``python -m calibration.evaluate --fit --save-calibrator <path>`` once real
# labeled data exists (see docs/confidence_calibration.md). It is applied here
# with a self-contained histogram-binning lookup rather than importing the
# calibration package, because this module is fetched standalone into Colab.
# With no calibrator file present, behaviour is unchanged (raw scores only).
CALIBRATOR_ENV = 'CONTRACT_RISK_CALIBRATOR'


def load_calibrator(path=None):
    """Return a calibrator dict ``{'n_bins', 'bin_accuracy'}`` or None.

    Resolution order: explicit ``path`` -> ``$CONTRACT_RISK_CALIBRATOR`` ->
    ``calibration/calibrator.json`` next to this module. Missing or malformed
    files yield None so dashboard generation never fails because of calibration.
    """
    candidate = path or os.environ.get(CALIBRATOR_ENV) or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'calibration', 'calibrator.json')
    if not os.path.isfile(candidate):
        return None
    try:
        with open(candidate, encoding='utf-8') as f:
            data = json.load(f)
        n_bins = int(data['n_bins'])
        bins = list(data['bin_accuracy'])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if n_bins < 1 or len(bins) != n_bins or not data.get('fitted', True):
        return None
    normalized_bins = []
    for value in bins:
        if value is None:
            normalized_bins.append(None)
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        score = float(value)
        if not 0.0 <= score <= 1.0:
            return None
        normalized_bins.append(score)
    return {'n_bins': n_bins, 'bin_accuracy': normalized_bins}


def calibrate_score(score, calibrator):
    """Map a raw 0-1 confidence through a histogram-binning calibrator.

    Mirrors ``calibration.calibrator.HistogramBinningCalibrator.predict`` (a
    parity test keeps them in sync): the score's bin maps to that bin's learned
    accuracy, or to the bin midpoint if the bin was never seen during fitting.
    """
    n = calibrator['n_bins']
    c = min(1.0, max(0.0, float(score)))
    i = min(n - 1, int(c * n))
    learned = calibrator['bin_accuracy'][i]
    if learned is None:
        return round((i + 0.5) / n, 4)
    return round(float(learned), 4)


def attach_confidence(risks, clauses, playbook, calibrator=None):
    """Attach a ``confidence`` object to each risk; return an aggregate summary.

    Run after dedupe so the aggregate counts reflect the final risk set. The
    per-risk source clause and playbook entry are recomputed here (both are pure
    functions) to keep this pass independent of the reasoning/playbook passes.

    When a ``calibrator`` is supplied, each confidence also gets a
    ``calibratedScore`` and the summary reports ``meanCalibratedConfidence``.
    The raw ``score`` and the review policy are left unchanged.
    """
    review_count = 0
    total = 0.0
    total_cal = 0.0
    for r in risks:
        source = _find_source_clause(r, clauses)
        entry = match_playbook_entry(r, playbook)
        conf = assess_risk_confidence(r, source, entry)
        if calibrator is not None:
            conf['calibratedScore'] = calibrate_score(conf['score'], calibrator)
            total_cal += conf['calibratedScore']
        r['confidence'] = conf
        total += conf['score']
        if conf['reviewRequired']:
            review_count += 1
    n = len(risks)
    mean = round(total / n, 2) if n else 1.0
    summary = {
        'riskCount': n,
        'reviewRequired': review_count,
        'meanConfidence': mean,
        'confidenceLevel': _confidence_level(mean),
        'autoAcceptable': n > 0 and review_count == 0,
        'calibrated': calibrator is not None,
    }
    if calibrator is not None:
        summary['meanCalibratedConfidence'] = round(total_cal / n, 2) if n else 1.0
    return summary


# --- Contract metadata + timeline --------------------------------------------
# The pipeline's metadata-extraction node writes a dict into state['metadata'].
# It is LLM output, so key casing / shape varies; normalize defensively.

_DATE_FORMATS = ('%Y-%m-%d', '%m/%d/%Y', '%d/%m/%Y', '%B %d, %Y', '%b %d, %Y',
                 '%d %B %Y', '%d %b %Y', '%Y/%m/%d')


def _parse_date(value):
    """Parse a date string in a few common formats; return a datetime or None."""
    if not value or not isinstance(value, str):
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(value.strip(), fmt)
        except ValueError:
            continue
    return None


def _build_metadata(state):
    """Normalize state['metadata'] (LLM output) into the CONTRACT_DATA shape."""
    raw = state.get('metadata') or {}
    # Index the raw dict by a normalized key (lowercase, no spaces/underscores).
    norm = {k.lower().replace('_', '').replace(' ', ''): v
            for k, v in raw.items()} if isinstance(raw, dict) else {}

    def pick(*keys, default=''):
        for k in keys:
            v = norm.get(k)
            if v:
                return v
        return default

    parties = pick('parties', default=[])
    if isinstance(parties, str):
        parties = [p.strip() for p in re.split(r'\s+(?:and|&)\s+|,', parties) if p.strip()]
    if not isinstance(parties, list):
        parties = []

    # Legacy fallback: dates may arrive as flat state keys from older callers.
    eff = pick('effectivedate', 'startdate', 'commencementdate',
               default=state.get('effective_date', ''))
    exp = pick('expirationdate', 'enddate', 'expirydate', 'terminationdate',
               default=state.get('expiration_date', ''))

    return {
        'title': pick('title', 'agreement', default='Contract Analysis Results') or 'Contract Analysis Results',
        'parties': parties,
        'effectiveDate': eff or '',
        'expirationDate': exp or '',
        'contractValue': pick('contractvalue', 'value', 'totalvalue', default='N/A') or 'N/A',
        'jurisdiction': pick('jurisdiction', 'governinglaw', 'law', default='N/A') or 'N/A',
    }


def _build_timeline(metadata):
    """Derive timeline events from extracted dates. Empty if no dates parse."""
    eff = _parse_date(metadata.get('effectiveDate', ''))
    exp = _parse_date(metadata.get('expirationDate', ''))
    events = []
    if eff:
        events.append((eff, 'Contract Effective', 'milestone'))
    if eff and exp and exp > eff:
        mid = eff + (exp - eff) / 2
        events.append((mid, 'Mid-term Review', 'review'))
        notice = exp - timedelta(days=30)
        if notice > eff:
            events.append((notice, 'Termination Notice (30d)', 'deadline'))
    if exp:
        events.append((exp, 'Contract Expiration', 'milestone'))
    events.sort(key=lambda e: e[0])
    return [{'date': d.strftime('%Y-%m-%d'), 'event': name, 'type': kind}
            for d, name, kind in events]


# --- Manufacturer inventory recovery screening (CRA-02) -----------------------
# Manufacturing contracts only. Deterministic sentence matching against the
# playbook ``inventoryRecovery`` topics. Does not change scores, bands, or the
# score-audit schema.

_IR_STATUS_NOT_FOUND = 'Not found — check before signing'
_IR_STATUS_CONFLICTING = 'Conflicting terms — review before signing'
_IR_STATUS_EXPOSURE = 'Exposure — negotiate before signing'
_IR_STATUS_NEEDS_REVIEW = 'Needs review'
_IR_STATUS_COMMITMENT = 'Customer commitment stated'
_IR_LABEL_NOT_RESPONSIBLE = 'Customer not responsible'
_IR_LABEL_COMMITMENT = 'Customer commitment'
_IR_LABEL_NEEDS_REVIEW = 'Needs review'
_IR_SOURCE_CLAUSES = 'Based on extracted clauses only.'
_IR_NO_TEXT = 'No contract text available.'
_IR_UNAVAILABLE = 'Inventory recovery check unavailable.'
_IR_TRUNCATED = (
    'Contract text was truncated; inventory terms may be in the unread portion.'
)
_IR_PANEL_FOOTER = 'Screening only; not a legal approval.'
_IR_PROPOSED_ASK_LABEL = 'Proposed ask — not from the contract'
_IR_PANEL_TITLE = 'Inventory recovery — manufacturer view'

_IR_NOT_RESPONSIBLE_RES = (
    re.compile(r'\bCustomer\s+has\s+no\s+obligation\b', re.I),
    re.compile(
        r'\bCustomer\s+shall\s+not\s+(?:purchase|buy|pay|reimburse)\b', re.I
    ),
    re.compile(
        r'\bCustomer\s+will\s+not\s+(?:purchase|buy|pay|reimburse)\b', re.I
    ),
    re.compile(
        r'\bCustomer\s+shall\s+not\s+be\s+'
        r'(?:required|obligated|responsible|liable)\b',
        re.I,
    ),
    re.compile(
        r'\bCustomer\s+is\s+not\s+(?:required|obligated|responsible|liable)\b',
        re.I,
    ),
    re.compile(r'\bManufacturer\s+shall\s+bear\b', re.I),
)
_IR_COMMITMENT_RE = re.compile(
    r'\bCustomer\s+(?:shall|will|must)\s+(?:purchase|buy|pay|reimburse)\b',
    re.I,
)
_IR_COMMITMENT_EXCLUSIONS = (
    re.compile(r'\bunless\b', re.I),
    re.compile(r'\bexcept\b', re.I),
    re.compile(r'\bcapped\b', re.I),
    re.compile(r'\bup\s+to\b', re.I),
    re.compile(r'\bsubject\s+to\b', re.I),
    re.compile(r'\bmay\b', re.I),
)


def _normalize_ws(text):
    """Collapse all whitespace runs (including newlines) to a single space."""
    return re.sub(r'\s+', ' ', str(text or '')).strip()


def _split_contract_sentences(text):
    """Split contract text into sentences for inventory-recovery matching.

    Single line breaks become spaces. Splits after ``.``, ``!``, or ``?`` when
    followed by whitespace or the end of the text, and at blank lines.
    """
    if not text:
        return []
    # Preserve blank-line boundaries, then flatten single newlines to spaces.
    chunks = re.split(r'\n\s*\n+', str(text))
    sentences = []
    for chunk in chunks:
        flat = _normalize_ws(chunk.replace('\n', ' '))
        if not flat:
            continue
        parts = re.split(r'(?<=[.!?])(?:\s+|$)', flat)
        for part in parts:
            sentence = _normalize_ws(part)
            if sentence:
                sentences.append(sentence)
    return sentences


def _phrase_matches(sentence, phrase):
    """True when ``phrase`` appears as a whole word or phrase (case-insensitive)."""
    phrase = str(phrase or '').strip()
    if not phrase or not sentence:
        return False
    return re.search(
        r'(?i)\b' + re.escape(phrase) + r'\b',
        sentence,
    ) is not None


def _sentence_matches_topic(sentence, topic):
    """True when ``sentence`` matches the topic's any-terms or both-groups rule."""
    groups = topic.get('matchAllGroups')
    if groups:
        return all(
            any(_phrase_matches(sentence, term) for term in group)
            for group in groups
            if group
        )
    terms = topic.get('match') or []
    return any(_phrase_matches(sentence, term) for term in terms)


def _label_inventory_sentence(sentence):
    """Assign a sentence label by the CRA-02 priority order."""
    if any(pattern.search(sentence) for pattern in _IR_NOT_RESPONSIBLE_RES):
        return _IR_LABEL_NOT_RESPONSIBLE
    if _IR_COMMITMENT_RE.search(sentence) and not any(
        pattern.search(sentence) for pattern in _IR_COMMITMENT_EXCLUSIONS
    ):
        return _IR_LABEL_COMMITMENT
    return _IR_LABEL_NEEDS_REVIEW


def _topic_status(quotes):
    """Derive topic status from quote labels by the CRA-02 priority order."""
    if not quotes:
        return _IR_STATUS_NOT_FOUND
    labels = {q['label'] for q in quotes}
    has_nr = _IR_LABEL_NOT_RESPONSIBLE in labels
    has_commit = _IR_LABEL_COMMITMENT in labels
    has_review = _IR_LABEL_NEEDS_REVIEW in labels
    if has_nr and has_commit:
        return _IR_STATUS_CONFLICTING
    if has_nr:
        return _IR_STATUS_EXPOSURE
    if has_review:
        return _IR_STATUS_NEEDS_REVIEW
    if labels == {_IR_LABEL_COMMITMENT}:
        return _IR_STATUS_COMMITMENT
    return _IR_STATUS_NEEDS_REVIEW


def _inventory_recovery_source(state, clauses):
    """Return ``(text_units, source_label, note)`` for inventory matching.

    ``text_units`` is a list of ``(sentence, section)`` pairs. ``note`` is set
    when no usable text exists.
    """
    raw = state.get('contract_text')
    if isinstance(raw, str) and raw.strip():
        return [
            (sentence, '')
            for sentence in _split_contract_sentences(raw)
        ], None, None

    units = []
    for clause in clauses or []:
        extracted = clause.get('extractedClause') or ''
        if not str(extracted).strip():
            continue
        section = str(clause.get('section') or '').strip()
        for sentence in _split_contract_sentences(extracted):
            units.append((sentence, section))
    if units:
        return units, _IR_SOURCE_CLAUSES, None
    return [], None, _IR_NO_TEXT


def build_inventory_recovery(state, playbook, clauses):
    """Build the manufacturer inventory-recovery screening object, or ``None``.

    Only manufacturing contracts receive a result. A manufacturing contract
    whose loaded playbook lacks ``inventoryRecovery`` returns an unavailable
    marker. Non-manufacturing (or missing) ``contract_type`` returns ``None``.
    """
    if state.get('contract_type') != 'manufacturing':
        return None

    config = playbook.get('inventoryRecovery') if isinstance(playbook, dict) else None
    local = state.get('local_llm') if isinstance(state.get('local_llm'), dict) else {}
    truncated = local.get('truncated') is True

    if not isinstance(config, dict) or not isinstance(config.get('topics'), list):
        return {
            'unavailable': True,
            'message': _IR_UNAVAILABLE,
            'truncatedWarning': truncated,
        }

    units, source_label, note = _inventory_recovery_source(state, clauses)
    topics_out = []
    for topic in config['topics']:
        if not isinstance(topic, dict):
            continue
        quotes = []
        seen = set()
        for sentence, section in units:
            if not _sentence_matches_topic(sentence, topic):
                continue
            quote_text = _normalize_ws(sentence)
            key = (quote_text.lower(), section)
            if key in seen:
                continue
            seen.add(key)
            quote = {
                'text': quote_text,
                'label': _label_inventory_sentence(quote_text),
            }
            if section:
                quote['section'] = section
            quotes.append(quote)
        status = _topic_status(quotes)
        entry = {
            'id': str(topic.get('id') or ''),
            'title': str(topic.get('title') or ''),
            'status': status,
            'quotes': quotes,
        }
        if status != _IR_STATUS_COMMITMENT:
            entry['proposedAsk'] = str(topic.get('proposedAsk') or '')
        topics_out.append(entry)

    result = {
        'unavailable': False,
        'topics': topics_out,
        'truncatedWarning': truncated,
    }
    if source_label:
        result['sourceLabel'] = source_label
    if note:
        result['note'] = note
    return result


def format_inventory_recovery_panel(inventory):
    """Return escaped static HTML for the inventory-recovery panel, or ``''``."""
    if not inventory:
        return ''

    parts = [
        '<section id="inventoryRecoveryPanel" class="card inventory-recovery-panel" '
        'aria-labelledby="inventoryRecoveryHeading">',
        f'<h2 class="section-title" id="inventoryRecoveryHeading">'
        f'{html.escape(_IR_PANEL_TITLE)}</h2>',
    ]

    if inventory.get('truncatedWarning'):
        parts.append(
            f'<p class="inventory-recovery-warning">'
            f'{html.escape(_IR_TRUNCATED)}</p>'
        )

    if inventory.get('unavailable'):
        parts.append(
            f'<p class="inventory-recovery-note">'
            f'{html.escape(inventory.get("message") or _IR_UNAVAILABLE)}</p>'
        )
    else:
        if inventory.get('sourceLabel'):
            parts.append(
                f'<p class="inventory-recovery-source">'
                f'{html.escape(inventory["sourceLabel"])}</p>'
            )
        if inventory.get('note'):
            parts.append(
                f'<p class="inventory-recovery-note">'
                f'{html.escape(inventory["note"])}</p>'
            )
        for topic in inventory.get('topics') or []:
            parts.append('<article class="inventory-recovery-topic">')
            parts.append(
                f'<h3 class="inventory-recovery-topic-title">'
                f'{html.escape(topic.get("title") or "")}</h3>'
            )
            parts.append(
                f'<p class="inventory-recovery-status">'
                f'{html.escape(topic.get("status") or "")}</p>'
            )
            for quote in topic.get('quotes') or []:
                parts.append('<blockquote class="inventory-recovery-quote">')
                parts.append(
                    f'<p class="inventory-recovery-quote-text">'
                    f'{html.escape(quote.get("text") or "")}</p>'
                )
                meta = html.escape(quote.get('label') or '')
                section = quote.get('section') or ''
                if section:
                    meta = f'{meta} · {html.escape(section)}'
                parts.append(
                    f'<p class="inventory-recovery-quote-label">{meta}</p>'
                )
                parts.append('</blockquote>')
            ask = topic.get('proposedAsk')
            if ask and topic.get('status') != _IR_STATUS_COMMITMENT:
                parts.append(
                    f'<p class="inventory-recovery-ask">'
                    f'<span class="inventory-recovery-ask-label">'
                    f'{html.escape(_IR_PROPOSED_ASK_LABEL)}</span>: '
                    f'{html.escape(ask)}</p>'
                )
            parts.append('</article>')

    parts.append(
        f'<p class="inventory-recovery-footer">'
        f'{html.escape(_IR_PANEL_FOOTER)}</p>'
    )
    parts.append('</section>')
    return ''.join(parts)


def inject_inventory_recovery_panel(page: str, data: dict) -> str:
    """Insert the inventory-recovery panel at the top of ``<main class="dashboard">``.

    Leaves the hashed inline script and CSP meta tag untouched. Non-manufacturing
    dashboards (no ``inventoryRecovery`` on ``data``) are unchanged.
    """
    panel = format_inventory_recovery_panel(data.get('inventoryRecovery'))
    if not panel:
        return page
    marker = '<main class="dashboard">'
    index = page.find(marker)
    if index == -1:
        raise ValueError('dashboard main element is missing')
    insert_at = index + len(marker)
    return page[:insert_at] + panel + page[insert_at:]


# --- Manufacturer demand-commitment screening (CRA-03) -----------------------
# Manufacturing contracts only. Deterministic sentence matching against the
# playbook ``demandCommitments`` topics. Reuses CRA-02 source selection and
# sentence splitting. Does not change scores, bands, CRA-02, or the audit.

_DC_STATUS_NOT_FOUND = _IR_STATUS_NOT_FOUND
_DC_STATUS_CONFLICTING = _IR_STATUS_CONFLICTING
_DC_STATUS_EXPOSURE = _IR_STATUS_EXPOSURE
_DC_STATUS_NEEDS_REVIEW = _IR_STATUS_NEEDS_REVIEW
_DC_STATUS_COMMITMENT = _IR_STATUS_COMMITMENT
_DC_LABEL_EXPOSURE = 'Manufacturer exposure'
_DC_LABEL_COMMITMENT = 'Customer commitment'
_DC_LABEL_NEEDS_REVIEW = 'Needs review'
_DC_UNAVAILABLE = 'Forecast and order commitment check unavailable.'
_DC_TRUNCATED = (
    'Contract text was truncated; forecast, lead-time and rescheduling '
    'terms may be in the unread portion.'
)
_DC_PANEL_FOOTER = _IR_PANEL_FOOTER
_DC_PROPOSED_ASK_LABEL = _IR_PROPOSED_ASK_LABEL
_DC_PANEL_TITLE = 'Forecast and order commitments — manufacturer view'

_DC_EXPOSURE_PHRASES = {
    'forecast_commitment': (
        'forecast is non-binding',
        'forecasts are non-binding',
        'forecast is nonbinding',
        'forecasts are nonbinding',
        'forecast is not binding',
        'forecasts are not binding',
        'forecast shall not be binding',
        'forecasts shall not be binding',
        'forecast will not be binding',
        'forecasts will not be binding',
        'non-binding forecast',
        'non-binding forecasts',
        'forecasts are for planning purposes only',
        'forecasts are provided for planning purposes only',
        'forecasts are estimates only',
        'Customer has no obligation',
        'Manufacturer shall bear',
    ),
    'long_lead_components': (
        'Manufacturer shall bear',
        'Manufacturer will bear',
        'Manufacturer must bear',
        "at Manufacturer's own risk",
        "at Manufacturer's sole risk",
        'Customer has no obligation',
        'Customer shall not reimburse',
        'Customer will not reimburse',
        'Customer shall not purchase',
        'Customer will not purchase',
        'Customer is not responsible',
        'Customer shall not be responsible',
    ),
}
_DC_RESCHEDULE_ACTION_PHRASES = (
    'Customer may reschedule',
    'Customer can reschedule',
    'Customer may cancel',
    'Customer can cancel',
    'Customer may defer',
    'Customer may postpone',
)
_DC_RESCHEDULE_QUALIFIER_PHRASES = (
    'at any time',
    'without charge',
    'without penalty',
    'without liability',
    'without cost',
    'for any reason',
    'at its sole discretion',
)
_DC_FORECAST_BINDING_PHRASES = (
    'forecast is binding',
    'forecasts are binding',
    'forecast shall be binding',
    'forecasts shall be binding',
    'forecast will be binding',
    'forecasts will be binding',
)
# Party-qualified binding: manufacturer-side only is not a customer commitment.
_DC_MANUFACTURER_BOUND_RE = re.compile(
    r'(?:'
    r'\bbinding\s+(?:on|upon)\s+(?:the\s+)?'
    r'(?:Manufacturer|Supplier|Seller|Contractor)\b'
    r'|\bbinds\s+(?:the\s+)?'
    r'(?:Manufacturer|Supplier|Seller|Contractor)\b'
    r'|\b(?:Manufacturer|Supplier|Seller|Contractor)\s+only\b'
    r')',
    re.I,
)
_DC_CUSTOMER_BOUND_RE = re.compile(
    r'(?:'
    r'\bbinding\s+(?:on|upon)\s+(?:the\s+)?'
    r'(?:Customer|Buyer)\b'
    r'|\bbinds\s+(?:the\s+)?(?:Customer|Buyer)\b'
    r')',
    re.I,
)
# Joint lists name Customer/Buyer after a manufacturer-side party without a
# second "binding on" prefix (either party order is covered with the regex above).
_DC_JOINT_CUSTOMER_BOUND_RE = re.compile(
    r'\bbinding\s+(?:on|upon)\s+(?:both\s+)?'
    r'(?:(?:the\s+)?'
    r'(?:Manufacturer|Supplier|Seller|Contractor)'
    r'\s*(?:,|/|&|and)\s*)+'
    r'(?:the\s+)?(?:Customer|Buyer)\b',
    re.I,
)
_DC_COMMITMENT_RE = re.compile(
    r'\bCustomer\s+(?:shall|will|must)\s+(?:purchase|pay|reimburse)\b',
    re.I,
)
_DC_COMMITMENT_EXCLUSIONS = (
    re.compile(r'\bunless\b', re.I),
    re.compile(r'\bexcept\b', re.I),
    re.compile(r'\bcapped\b', re.I),
    re.compile(r'\bup\s+to\b', re.I),
    re.compile(r'\bsubject\s+to\b', re.I),
    re.compile(r'\bmay\b', re.I),
    re.compile(r'\bif\b', re.I),
    re.compile(r'\bprovided\s+that\b', re.I),
    re.compile(r'\bnot\b', re.I),
    re.compile(r'\bno\b', re.I),
    re.compile(r'\bnever\b', re.I),
)


def _normalize_apostrophes(text):
    """Map curly apostrophes to straight ones for CRA-03 matching only."""
    return str(text or '').replace('\u2019', "'").replace('\u2018', "'")


def _phrase_matches_dc(sentence, phrase):
    """Whole-word phrase match with curly-apostrophe normalization (CRA-03)."""
    return _phrase_matches(
        _normalize_apostrophes(sentence),
        _normalize_apostrophes(phrase),
    )


def _sentence_matches_dc_topic(sentence, topic):
    """True when ``sentence`` matches a demand-commitment topic's match terms."""
    groups = topic.get('matchAllGroups')
    if groups:
        return all(
            any(_phrase_matches_dc(sentence, term) for term in group)
            for group in groups
            if group
        )
    terms = topic.get('match') or []
    return any(_phrase_matches_dc(sentence, term) for term in terms)


def _dc_has_exposure(sentence, topic_id):
    """True when the sentence matches an exposure pattern for ``topic_id``."""
    if topic_id == 'reschedule_cancellation':
        if _phrase_matches_dc(sentence, 'Manufacturer shall bear'):
            return True
        has_action = any(
            _phrase_matches_dc(sentence, phrase)
            for phrase in _DC_RESCHEDULE_ACTION_PHRASES
        )
        has_qualifier = any(
            _phrase_matches_dc(sentence, phrase)
            for phrase in _DC_RESCHEDULE_QUALIFIER_PHRASES
        )
        return has_action and has_qualifier
    phrases = _DC_EXPOSURE_PHRASES.get(topic_id) or ()
    return any(_phrase_matches_dc(sentence, phrase) for phrase in phrases)


def _dc_forecast_binding_is_manufacturer_only(sentence):
    """True when binding language names only a manufacturer-side party."""
    match_text = _normalize_apostrophes(sentence)
    if not _DC_MANUFACTURER_BOUND_RE.search(match_text):
        return False
    if _DC_CUSTOMER_BOUND_RE.search(match_text):
        return False
    # "binding on Manufacturer and Customer" (and Supplier/Buyer variants)
    # is a joint customer commitment, not manufacturer-only.
    return _DC_JOINT_CUSTOMER_BOUND_RE.search(match_text) is None


def _dc_has_commitment(sentence, topic_id):
    """True when the sentence matches a commitment pattern for ``topic_id``."""
    match_text = _normalize_apostrophes(sentence)
    if topic_id == 'forecast_commitment':
        if any(
            _phrase_matches_dc(sentence, phrase)
            for phrase in _DC_FORECAST_BINDING_PHRASES
        ) and not _dc_forecast_binding_is_manufacturer_only(sentence):
            return True
    return _DC_COMMITMENT_RE.search(match_text) is not None


def _dc_commitment_clean(sentence):
    """True when a commitment sentence has none of the exclusion whole-words."""
    match_text = _normalize_apostrophes(sentence)
    return not any(pattern.search(match_text) for pattern in _DC_COMMITMENT_EXCLUSIONS)


def _label_demand_sentence(sentence, topic_id):
    """Assign a sentence label by the CRA-03 priority order for one topic."""
    exposure = _dc_has_exposure(sentence, topic_id)
    commitment = _dc_has_commitment(sentence, topic_id)
    if exposure and commitment:
        return _DC_LABEL_NEEDS_REVIEW
    if exposure:
        return _DC_LABEL_EXPOSURE
    if commitment and _dc_commitment_clean(sentence):
        return _DC_LABEL_COMMITMENT
    return _DC_LABEL_NEEDS_REVIEW


def _demand_topic_status(quotes):
    """Derive topic status from quote labels by the CRA-03 priority order."""
    if not quotes:
        return _DC_STATUS_NOT_FOUND
    labels = {q['label'] for q in quotes}
    has_exposure = _DC_LABEL_EXPOSURE in labels
    has_commit = _DC_LABEL_COMMITMENT in labels
    has_review = _DC_LABEL_NEEDS_REVIEW in labels
    if has_exposure and has_commit:
        return _DC_STATUS_CONFLICTING
    if has_exposure:
        return _DC_STATUS_EXPOSURE
    if has_review:
        return _DC_STATUS_NEEDS_REVIEW
    if labels == {_DC_LABEL_COMMITMENT}:
        return _DC_STATUS_COMMITMENT
    return _DC_STATUS_NEEDS_REVIEW


def build_demand_commitments(state, playbook, clauses):
    """Build the manufacturer demand-commitment screening object, or ``None``.

    Only manufacturing contracts receive a result. A manufacturing contract
    whose loaded playbook lacks ``demandCommitments`` returns an unavailable
    marker. Non-manufacturing (or missing) ``contract_type`` returns ``None``.
    Inventory recovery is checked independently.
    """
    if state.get('contract_type') != 'manufacturing':
        return None

    config = playbook.get('demandCommitments') if isinstance(playbook, dict) else None
    local = state.get('local_llm') if isinstance(state.get('local_llm'), dict) else {}
    truncated = local.get('truncated') is True

    if not isinstance(config, dict) or not isinstance(config.get('topics'), list):
        return {
            'unavailable': True,
            'message': _DC_UNAVAILABLE,
            'truncatedWarning': truncated,
        }

    # Reuse CRA-02 source selection unchanged.
    units, source_label, note = _inventory_recovery_source(state, clauses)
    topics_out = []
    for topic in config['topics']:
        if not isinstance(topic, dict):
            continue
        topic_id = str(topic.get('id') or '')
        quotes = []
        seen = set()
        for sentence, section in units:
            if not _sentence_matches_dc_topic(sentence, topic):
                continue
            quote_text = _normalize_ws(sentence)
            key = (quote_text.lower(), section)
            if key in seen:
                continue
            seen.add(key)
            quote = {
                'text': quote_text,
                'label': _label_demand_sentence(quote_text, topic_id),
            }
            if section:
                quote['section'] = section
            quotes.append(quote)
        status = _demand_topic_status(quotes)
        entry = {
            'id': topic_id,
            'title': str(topic.get('title') or ''),
            'status': status,
            'quotes': quotes,
        }
        if status != _DC_STATUS_COMMITMENT:
            entry['proposedAsk'] = str(topic.get('proposedAsk') or '')
        topics_out.append(entry)

    result = {
        'unavailable': False,
        'topics': topics_out,
        'truncatedWarning': truncated,
    }
    if source_label:
        result['sourceLabel'] = source_label
    if note:
        result['note'] = note
    return result


def format_demand_commitments_panel(demand):
    """Return escaped static HTML for the demand-commitments panel, or ``''``."""
    if not demand:
        return ''

    parts = [
        '<section id="demandCommitmentsPanel" class="card demand-commitments-panel" '
        'aria-labelledby="demandCommitmentsHeading">',
        f'<h2 class="section-title" id="demandCommitmentsHeading">'
        f'{html.escape(_DC_PANEL_TITLE)}</h2>',
    ]

    if demand.get('truncatedWarning'):
        parts.append(
            f'<p class="demand-commitments-warning">'
            f'{html.escape(_DC_TRUNCATED)}</p>'
        )

    if demand.get('unavailable'):
        parts.append(
            f'<p class="demand-commitments-note">'
            f'{html.escape(demand.get("message") or _DC_UNAVAILABLE)}</p>'
        )
    else:
        if demand.get('sourceLabel'):
            parts.append(
                f'<p class="demand-commitments-source">'
                f'{html.escape(demand["sourceLabel"])}</p>'
            )
        if demand.get('note'):
            parts.append(
                f'<p class="demand-commitments-note">'
                f'{html.escape(demand["note"])}</p>'
            )
        for topic in demand.get('topics') or []:
            parts.append('<article class="demand-commitments-topic">')
            parts.append(
                f'<h3 class="demand-commitments-topic-title">'
                f'{html.escape(topic.get("title") or "")}</h3>'
            )
            parts.append(
                f'<p class="demand-commitments-status">'
                f'{html.escape(topic.get("status") or "")}</p>'
            )
            for quote in topic.get('quotes') or []:
                parts.append('<blockquote class="demand-commitments-quote">')
                parts.append(
                    f'<p class="demand-commitments-quote-text">'
                    f'{html.escape(quote.get("text") or "")}</p>'
                )
                meta = html.escape(quote.get('label') or '')
                section = quote.get('section') or ''
                if section:
                    meta = f'{meta} · {html.escape(section)}'
                parts.append(
                    f'<p class="demand-commitments-quote-label">{meta}</p>'
                )
                parts.append('</blockquote>')
            ask = topic.get('proposedAsk')
            if ask and topic.get('status') != _DC_STATUS_COMMITMENT:
                parts.append(
                    f'<p class="demand-commitments-ask">'
                    f'<span class="demand-commitments-ask-label">'
                    f'{html.escape(_DC_PROPOSED_ASK_LABEL)}</span>: '
                    f'{html.escape(ask)}</p>'
                )
            parts.append('</article>')

    parts.append(
        f'<p class="demand-commitments-footer">'
        f'{html.escape(_DC_PANEL_FOOTER)}</p>'
    )
    parts.append('</section>')
    return ''.join(parts)


def inject_demand_commitments_panel(page: str, data: dict) -> str:
    """Insert the demand-commitments panel after inventory recovery, above stats.

    Leaves the hashed inline script and CSP meta tag untouched. Non-manufacturing
    dashboards (no ``demandCommitments`` on ``data``) are unchanged.
    """
    panel = format_demand_commitments_panel(data.get('demandCommitments'))
    if not panel:
        return page
    stats_marker = '<section class="stats-bar" id="statsBar">'
    index = page.find(stats_marker)
    if index == -1:
        raise ValueError('dashboard stats bar is missing')
    return page[:index] + panel + page[index:]


# --- Manufacturer pricing / tariff / payment screening (CRA-04) --------------
# Manufacturing contracts only. Deterministic sentence matching against the
# playbook ``pricingPayment`` topics. Reuses CRA-02/CRA-03 source selection,
# sentence splitting, and curly-apostrophe normalization. Does not change
# scores, bands, CRA-02, CRA-03, or the audit.

_PP_STATUS_NOT_FOUND = _IR_STATUS_NOT_FOUND
_PP_STATUS_CONFLICTING = _IR_STATUS_CONFLICTING
_PP_STATUS_EXPOSURE = _IR_STATUS_EXPOSURE
_PP_STATUS_NEEDS_REVIEW = _IR_STATUS_NEEDS_REVIEW
_PP_STATUS_COMMITMENT = _IR_STATUS_COMMITMENT
_PP_LABEL_EXPOSURE = 'Manufacturer exposure'
_PP_LABEL_COMMITMENT = 'Customer commitment'
_PP_LABEL_NEEDS_REVIEW = 'Needs review'
_PP_UNAVAILABLE = 'Pricing, tariff and payment check unavailable.'
_PP_TRUNCATED = (
    'Contract text was truncated; pricing, tariff and payment terms may be '
    'in the unread portion.'
)
_PP_PANEL_FOOTER = _IR_PANEL_FOOTER
_PP_PROPOSED_ASK_LABEL = _IR_PROPOSED_ASK_LABEL
_PP_PANEL_TITLE = 'Pricing, tariffs and payment — manufacturer view'

_PP_EXPOSURE_PHRASES = {
    'component_cost_change': (
        'fixed price',
        'fixed prices',
        'fixed pricing',
        'firm price',
        'firm prices',
        'prices are fixed',
        'prices shall remain fixed',
        'prices will remain fixed',
        'no price increase',
        'no price increases',
        'shall not increase prices',
        'may not increase prices',
        'Manufacturer shall bear',
        'Manufacturer will bear',
        "at Manufacturer's cost",
        "at Manufacturer's sole cost",
    ),
    'tariffs_duties': (
        'Manufacturer shall bear',
        'Manufacturer will bear',
        'Manufacturer is responsible for',
        'Manufacturer shall be responsible for',
        'included in the price',
        'included in the prices',
        "at Manufacturer's cost",
        'Customer shall not bear',
        'Customer is not responsible for',
    ),
    'payment_timing': (
        'net 90',
        'net 120',
        'ninety (90) days',
        'one hundred twenty (120) days',
        '120 days',
        'may withhold',
        'may set off',
        'may offset',
        'right to set off',
        'right of set-off',
        'may deduct',
        'right to deduct',
        'right of deduction',
        'withhold payment',
        'withholds payment',
        'withheld payment',
        'set off',
        'set-off',
        'right to offset',
        'right of offset',
    ),
}
_PP_PROTECTION_PHRASES = {
    'component_cost_change': (
        'Customer shall bear',
        'Customer will bear',
        'Customer shall pay',
        'Customer shall reimburse',
        'passed through to Customer',
        'pass through to Customer',
        'Manufacturer may adjust',
        'Manufacturer may increase',
    ),
    'tariffs_duties': (
        'Customer shall bear',
        'Customer will bear',
        'Customer shall pay',
        'Customer shall reimburse',
        'passed through to Customer',
        'pass through to Customer',
    ),
    'payment_timing': (
        'net 30',
        'net 45',
        'thirty (30) days',
        'forty-five (45) days',
        'in advance',
        'upon shipment',
        'interest on late',
        'late payment interest',
    ),
}
# Customer pay/bear/reimburse is protection only when the same clause
# allocates a cost change (not ordinary Schedule A prices) or a tariff.
_PP_CUSTOMER_PAY_PROTECTION = (
    'Customer shall bear',
    'Customer will bear',
    'Customer shall pay',
    'Customer shall reimburse',
)
_PP_COST_CHANGE_SCOPE_RE = re.compile(
    r'(?:'
    r'\bcost\s+increases?\b|\bprice\s+increases?\b|\bprice\s+adjustments?\b|'
    r'\bcost\s+changes?\b|\bprice\s+changes?\b|'
    r'\bpass(?:ed)?[\s-]+through\b|\bsurcharges?\b|\bPPV\b|'
    r'\bmarket[\s-]+changes?\b'
    r')',
    re.I,
)
# ``Manufacturer may adjust/increase`` is protection only when the verb
# targets prices, pricing, charges, or costs — not delivery schedules.
_PP_MANUFACTURER_ADJUST_PROTECTION = (
    'Manufacturer may adjust',
    'Manufacturer may increase',
)
_PP_PRICE_ADJUST_SCOPE_RE = re.compile(
    r'\b(?:adjust(?:s|ed|ing)?|increas(?:e|es|ed|ing)|revis(?:e|es|ed|ing)|'
    r'pass(?:es|ed|ing)?[\s-]+through)\s+'
    r'(?:(?:the|any|all|its|their|documented|applicable|component|material|'
    r'unit|contract)\s+){0,4}'
    r'(?:prices?|pricing|charges?|costs?)\b',
    re.I,
)
_PP_TARIFF_SCOPE_RE = re.compile(
    r'\b(?:tariffs?|dut(?:y|ies)|customs|import\s+tax(?:es)?|'
    r'trade\s+remed(?:y|ies)|trade\s+charges?)\b',
    re.I,
)
_PP_INTEREST_PROTECTION = (
    'interest on late',
    'late payment interest',
)
# Duration / timing phrases count as payment protection only when the same
# clause imposes a payment obligation, not a dispute or notice deadline.
_PP_TIMING_DURATION_PROTECTION = frozenset({
    'thirty (30) days',
    'forty-five (45) days',
    'in advance',
    'upon shipment',
})
# A no-set-off prohibition with a carve-out still leaves Customer a
# withholding / set-off path, so it is not an unqualified commitment.
_PP_SETOFF_CARVEOUT_RE = re.compile(
    r'(?:'
    r'no\s+right\s+(?:of|to)\s+(?:set[\s-]?off|offset)|'
    r'without\s+(?:a\s+|any\s+)?(?:right\s+(?:of|to)\s+)?'
    r'(?:set[\s-]?off|offset)'
    r')'
    r'[^.]{0,120}?'
    r'\b(?:except(?:\s+for)?|other\s+than|unless|save\s+for)\b',
    re.I,
)
_PP_EXTENDED_PAYMENT_RE = re.compile(
    r'\b(?:due\s+)?within\s+(?:'
    r'(?P<num>\d{2,3})\s*(?:\([^)]+\)\s*)?|'
    r'(?P<spoken>'
    r'forty[- ](?:six|seven|eight|nine)|'
    r'fifty(?:[- ](?:one|two|three|four|five|six|seven|eight|nine))?|'
    r'sixty(?:[- ](?:one|two|three|four|five|six|seven|eight|nine))?|'
    r'seventy(?:[- ](?:one|two|three|four|five|six|seven|eight|nine))?|'
    r'eighty(?:[- ](?:one|two|three|four|five|six|seven|eight|nine))?|'
    r'ninety(?:[- ](?:one|two|three|four|five|six|seven|eight|nine))?|'
    r'one[- ]hundred(?:[- ](?:and[- ])?'
    r'(?:one|two|three|four|five|six|seven|eight|nine|ten|'
    r'eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|'
    r'eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|'
    r'eighty|ninety))?'
    r')\s*(?:\([^)]+\)\s*)?'
    r')days?\b',
    re.I,
)
_PP_INTEREST_WAIVER_RES = (
    re.compile(r'\bwaiv(?:e|ed|es|er|ing)\b', re.I),
    re.compile(r'\bno\s+late\s+payment\s+interest\b', re.I),
    re.compile(r'\bwithout\s+interest\b', re.I),
    re.compile(r'\bshall\s+not\s+accrue\s+interest\b', re.I),
    re.compile(r'\bwill\s+not\s+accrue\s+interest\b', re.I),
    re.compile(r'\bdoes\s+not\s+accrue\s+interest\b', re.I),
    re.compile(r'\bno\s+interest\b', re.I),
)
# Withhold / set-off exposure phrases; negated rights are not exposure.
_PP_PAYMENT_RIGHT_EXPOSURE = frozenset({
    'may withhold',
    'may set off',
    'may offset',
    'right to set off',
    'right of set-off',
    'may deduct',
    'right to deduct',
    'right of deduction',
    'withhold payment',
    'withholds payment',
    'withheld payment',
    'set off',
    'set-off',
    'right to offset',
    'right of offset',
})
_PP_PAYMENT_RIGHT_NEGATION_RES = (
    re.compile(
        r'\bno\s+right\s+(?:of|to)\s+'
        r'(?:set[\s-]?off|offset|withhold(?:ing)?|deduct(?:ion)?s?)\b',
        re.I,
    ),
    re.compile(
        r'\bshall\s+(?:have\s+)?no\s+right\s+(?:of|to)\s+'
        r'(?:set[\s-]?off|offset|withhold(?:ing)?|deduct(?:ion)?s?)\b',
        re.I,
    ),
    re.compile(
        r'\bwithout\s+(?:a\s+|any\s+)?'
        r'(?:right\s+(?:of|to)\s+)?'
        r'(?:set[\s-]?off|offset|withholding)\b',
        re.I,
    ),
    re.compile(
        r'\b(?:may|shall|will|must)\s+not\s+'
        r'(?:withhold|set[\s-]?off|offset|deduct)\b',
        re.I,
    ),
    re.compile(
        r'\bnot\s+(?:be\s+)?'
        r'(?:entitled|permitted|allowed)\s+to\s+'
        r'(?:withhold|set[\s-]?off|offset|deduct)\b',
        re.I,
    ),
)
# Bare ``and`` / ``or`` / ``but`` splits only when a new obligation subject
# follows, so ``taxes and duties`` stays one clause while
# ``..., and Manufacturer shall bear tariffs`` still splits.
# Keep the capital-letter subject lookahead case-sensitive; only the
# conjunction and modal words are case-insensitive.
_PP_CLAUSE_SPLIT_RE = re.compile(
    r'\s*(?:'
    r';+'
    r'|,\s*(?i:and|or|but)\b'
    r'|\b(?i:and|or|but)\s+(?=[A-Z][\w\'-]*(?:\s+[A-Z][\w\'-]*)*\s+'
    r'(?i:shall|will|may|must|is|are|has|have)\b)'
    r')\s*',
)
# CRA-04 uses ``may not`` (not bare ``may``) so ``Manufacturer may adjust``
# remains a clean customer-commitment protection hit.
_PP_COMMITMENT_EXCLUSIONS = (
    re.compile(r'\bunless\b', re.I),
    re.compile(r'\bexcept\b', re.I),
    re.compile(r'\bcapped\b', re.I),
    re.compile(r'\bup\s+to\b', re.I),
    re.compile(r'\bsubject\s+to\b', re.I),
    re.compile(r'\bmay\s+not\b', re.I),
    re.compile(r'\bif\b', re.I),
    re.compile(r'\bprovided\s+that\b', re.I),
    re.compile(r'\bnot\b', re.I),
    re.compile(r'\bno\b', re.I),
    re.compile(r'\bnever\b', re.I),
)


def _phrase_matches_pp(sentence, phrase):
    """Whole-word phrase match with curly-apostrophe normalization (CRA-04)."""
    return _phrase_matches(
        _normalize_apostrophes(sentence),
        _normalize_apostrophes(phrase),
    )


# A delivery/notice clock does not become a payment clock merely because
# both use "within N days of receipt". Keep genuine invoice quotes for review.
_PP_PAYMENT_CONTEXT_RE = re.compile(
    r'\b(?:pay|pays|paid|payable|payments?|invoice[sd]?|remit\w*|remittance|'
    r'net\s+\d+|withhold\w*|withheld|set[\s-]?off|offset\w*|deduct\w*)\b',
    re.I,
)
# "after receipt of payment" only starts a clock; it is not what must be done.
_PP_PAYMENT_TRIGGER_RE = re.compile(
    r'\b(?:days?\s+(?:of|after|from|following)|upon|after|following)\s+(?:'
    r'(?:(?:the|its|their|such|any|all|each|full|initial|advance|final|down|'
    r'invoice|date|of|receipt|receiving|(?:customer|buyer|purchaser)\'s)\s+)*'
    r'payments?\b(?!\s+(?:is|are|shall|will|must|may|becomes?|terms?|due)\b)|'
    r'(?:the\s+)?(?:customer|buyer|purchaser)\s+(?:has\s+)?(?:pays|paid)\b)',
    re.I,
)
# What a "within N days" window governs. ``pay`` and ``other`` are actions and
# the one nearest the window wins; the ``weak_pay`` noun counts only when no
# action has been seen. Only listed payment verbs count as paying, so
# "calculate payment within 60 days" is a deadline for something else.
_PP_NOT_A_PAYMENT = (
    r'(?:disput\w*|notices?|proofs?|evidence|confirmations?|records?|details?|'
    r'reports?|requests?|receipts?|statements?|claims?|objections?|instructions?|'
    r'information|documentation|schedules?|audits?|reviews?|queries|calculations?)'
)
_PP_PAYMENT_NOUN = rf'payments?\b(?!\s+{_PP_NOT_A_PAYMENT}\b)'
_PP_PAY_ACTION = (
    r'(?:pay|pays|paid|payable|remit|remits|remitted|remittance|net\s+\d+|'
    r'(?:make|submit|provide|deliver|render|issue|send|tender|process|wire|'
    r'arrange|settle|complete|effect|release|transfer|transmit|initiate|execute)s?\s+'
    rf'(?:(?!{_PP_NOT_A_PAYMENT}\b)\w+\s+){{0,3}}?{_PP_PAYMENT_NOUN}|'
    r'settles?\s+(?:\w+\s+){0,3}?(?:invoices?|amounts?|sums?|balances?))'
)
_PP_WINDOW_ACTION_RE = re.compile(
    r'\b(?:'
    rf'(?P<pay>{_PP_PAY_ACTION}|payment\s+(?:terms?|period|window)|'
    r'payments?\s+(?:shall|will|must|may)\s+(?:(?:not|be|\w+ly)\s+)*'
    r'(?:due|made|paid|received|wired|sent|remitted|settled|completed|effected|'
    r'processed|released|transferred|transmitted|tendered|issued|initiated|delivered|'
    r'submitted|provided|rendered|executed|arranged|posted|credited|cleared|run|extend)|'
    rf'(?:payments?|invoices?|amounts?|sums?|balances?|fees|charges|deposits?)\b'
    rf'(?!\s+{_PP_NOT_A_PAYMENT}\b)[^;]{{0,80}}?'
    r'\b(?:is|are|be|becomes?|falls?)\s+(?:due|made|received|settled))|'
    r'(?P<other>disput\w*|'
    r'to\s+(?:contest|challenge|question|audit|review|reject|withhold|suspend|'
    r'acknowledge|confirm|verify|notify|calculate|approve|schedule|refund|return)|'
    r'(?:shall|will|must|may)\s+(?:(?:not|be|\w+ly)\s+)*'
    rf'(?!(?:{_PP_PAY_ACTION}|due|made|received|not|be|\w+ly|and|within)\b)\w+)|'
    r'(?P<weak_pay>payments?)'
    r')\b',
    re.I,
)
# "an invoice in dispute" and "disputed amounts" describe what is paid; only
# "dispute payment" or "must be disputed" is something done by a deadline.
_PP_DISPUTE_MODIFIER_RE = re.compile(
    r'(?P<action>\b(?:shall|will|must|may)\s+(?:not\s+)?be\s+(?:\w+ly\s+)?disputed\b)|'
    r'\b(?:in|under|without|subject\s+to)\s+(?:(?:any|a|good[\s-]faith|bona\s+fide)\s+)*'
    r'disputes?\b|\bdisputed\b',
    re.I,
)
_PP_CUSTOMER = r'\b(?:customer|buyer|purchaser)'
_PP_SUPPLIER = r'\b(?:manufacturer|supplier|seller|contractor)'
_PP_SETOFF_ACT = r'(?:set[\s-]?off|offset|withhold(?:ing)?|deduct(?:ion)?s?)\b'
# The prohibition must bind Customer: as its subject, or on Customer's payment.
_PP_CUSTOMER_PROHIBITION_RES = (
    re.compile(
        _PP_CUSTOMER + r'\s+(?:(?:shall|will|may|must)\b(?:\s*,[^,;]{1,80},)?\s*)?'
        r'(?:(?:have|has)\s+no\s+right\s+(?:of|to)\s+|'
        r'not\s+|(?:is\s+not|be\s+not|not\s+be)\s+'
        r'(?:entitled|permitted|allowed)\s+to\s+)' + _PP_SETOFF_ACT,
        re.I,
    ),
    re.compile(
        _PP_CUSTOMER + r'\s+(?:(?:shall|will|must)\s+)?(?:\w+ly\s+)?'
        r'(?:pay|pays|remit|remits|make|makes)\b'
        rf'(?:(?!{_PP_SUPPLIER}\s+(?:shall|will|may|must|has|is)\b)[^;])*?'
        r'\bwithout\s+(?:a\s+|any\s+)?(?:right\s+(?:of|to)\s+)?' + _PP_SETOFF_ACT,
        re.I,
    ),
)
# A trailing "if any" qualifies nothing; "if any invoice is ..." is a condition.
_PP_PROHIBITION_CONDITION_RE = re.compile(
    r'\b(?:if(?!\s+any\s*(?:[.,;)]|$))|unless|except|until|provided|subject\s+to|'
    r'to\s+the\s+extent|other\s+than|save\s+for|only|when(?!\s+due\b)|where|'
    r'(?:so|as)\s+long\s+as|in\s+the\s+event|in\s+case)\b',
    re.I,
)
# "no circumstance exists in which Customer [may withhold]": the text just
# before a withholding phrase that denies the right instead of granting it.
_PP_DENIED_RIGHT_RE = re.compile(
    r'\bno\s+(?:circumstances?|event|case|instance|situation|time)\s+'
    r'(?:(?:exists?|arises?|is|are)\s+)?'
    r'(?:(?:in|under|by|on)\s+which\s+|where\s+|when\s+|whereby\s+|that\s+)?'
    r'(?:(?:shall|will|may|must|can)\s+)?(?:(?:the\s+)?(?:customer|buyer|purchaser)\s+)?'
    r'(?:may\s+)?(?:be\s+(?:entitled|permitted|allowed)\s+to\s+)?'
    r'(?:have\s+(?:the\s+|a\s+|any\s+)?)?(?:right\s+(?:of|to)\s+)?$',
    re.I,
)
_PP_SUPPLIER_SUBJECT_RE = re.compile(
    _PP_SUPPLIER + r'\s+(?:shall|will|may|must|has|is)\b', re.I,
)
_PP_SUPPLIER_HAS_RIGHT_RE = re.compile(
    _PP_SUPPLIER + r'\s+(?:(?:shall|will)\s+have|has|retains?|reserves?)\s+'
    r'(?:the\s+|a\s+|any\s+)?(?:right\s+(?:of|to)\s+)?$',
    re.I,
)
_PP_LIMIT_RE = re.compile(
    r'\b(?:limited\s+to|not\s+exceed|maximum|ceiling|caps?)\b', re.I,
)
# A separate clause's limit is unrelated only when it is bound to a named
# operational metric and nothing in the clause refers to money or the
# recovery. A bare or "eligible" quantity could cap what is recovered, so a
# quantity counts only as an order, storage or production quantity. An
# ambiguous cap stays a limit.
_PP_OPERATION = (
    r'(?:storage|warehouse|inventory|stock|order|production|manufacturing|assembly|plant|'
    r'line|batch|lot|shipment|shipping|delivery|pallet|container|tooling|test)'
)
# Storage-type costs are independent of the playbook's covered costs. Production
# and delivery words are not: "production labor" and "freight for delivery" are
# covered costs, so those words clear only something that is not a cost.
_PP_INDEPENDENT_OPERATION_RE = re.compile(
    r'\b(?:storage|warehouse|inventory|stock|order|plant|line|batch|lot|pallet|container|'
    r'tooling|test)\b',
    re.I,
)
_PP_COVERED_COST_RE = re.compile(
    r'\b(?:labou?r|freight|components?|(?:raw\s+)?materials?)\b', re.I,
)
_PP_ANY_COST_RE = re.compile(
    r'\b(?:costs?|prices?|pricing|charges?|surcharges?|fees?|expenses?)\b', re.I,
)
# Words that go on describing the same thing; others start a time or condition.
_PP_DESCRIBES_RE = re.compile(
    r'(?:from|of|in|to|for|with|resulting|arising|attributable|caused|related)$', re.I,
)
_PP_METRIC = (
    r'(?:(?:(?:available|total|permitted|allowable|physical|rated|operating|on[\s-]hand|'
    r'purchase|daily|weekly|monthly|annual|unit|'
    rf'{_PP_OPERATION})\s+){{0,3}}?'
    r'(?:capacity|storage|inventory|stock|lead[\s-]+times?|temperatures?|humidity|weights?|'
    r'heights?|dimensions?|headcount|throughput|utili[sz]ation|batch\s+sizes?|order\s+sizes?|'
    rf'{_PP_OPERATION}\s+(?:quantit(?:y|ies)|volumes?|output|units?)|'
    rf'(?:quantit(?:y|ies)|volumes?|units?|pallets?)\s+per\s+{_PP_OPERATION})\b)'
)
_PP_METRIC_LIMIT_RE = re.compile(
    # "maximum storage capacity"
    rf'\b(?:maximum|ceiling|caps?)\s+{_PP_METRIC}|'
    # "Storage capacity has a maximum of 500": the metric is the subject
    r'^(?:(?:the|manufacturer\'s|supplier\'s|seller\'s)\s+)?'
    rf'{_PP_METRIC}\s+(?:shall|will|must|may|is|are|has|have)\b[^,]*?'
    r'\b(?:limited\s+to|maximum|ceiling|caps?)\b',
    re.I,
)
_PP_LIMIT_ON_RECOVERY_RE = re.compile(
    r'[$€£¥]|\b(?:USD|EUR|GBP|JPY|CNY|RMB|CAD|AUD|CHF|MXN|INR|SGD|dollars?|euros?|'
    r'pounds?|yen|yuan|pesos?|rupees?|francs?|costs?|prices?|pricing|increases?|'
    r'adjustments?|changes?|charges?|surcharges?|tariffs?|duties|amounts?|sums?|totals?|'
    r'aggregate|fees?|rates?|pay\w*|bear\w*|reimburs\w*|recover\w*|contribut\w*|'
    r'invoices?|interest|liabilit\w+|obligations?|responsibilit\w+|share|portion|it|'
    r'eligib\w+|qualif\w+|cover\w*|claim\w*|compensa\w+|allocat\w+|entitle\w*|'
    r'this|that|these|those|such)\b',
    re.I,
)
# A stated share below the whole: percentages, word and numeric fractions, and
# amounts measured from a threshold. 100% is the whole.
_PP_NUMBER_WORD = (
    r'(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|\w+teen|'
    r'(?:twen|thir|for|fif|six|seven|eigh|nine)ty|hundred|thousand)'
)
_PP_ORDINAL = (
    r'(?:third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth|'
    r'\w+teenth|\w+tieth|hundredth|thousandth)'
)
_PP_CURRENCY = (
    r'(?:[$€£¥]|\b(?:USD|EUR|GBP|JPY|CNY|RMB|CAD|AUD|CHF|MXN|INR|SGD)\b)'
)
_PP_SHARE_RE = re.compile(
    r'(?<![\d.])(?!100(?:\.0+)?\s*(?:%|per\s?cent))\d+(?:\.\d+)?\s*(?:%|per\s?cent(?:um)?\b)|'
    r'\b(?!hundred\b)[a-z]+\s+(?:\(\d+\)\s*)?per\s?cent(?:um)?\b|'
    r'\bhalf\b(?![\s-]+year)|\bhalves\b|'
    r'\b(?:one|three)[\s-]+quarters?\b|\bquarters?\s+of\s+(?!\d|(?:the|each|a)\s+\w*\s*year)|'
    # "two fifths", "one-eighth of", "a tenth of" but not "a third party"
    rf'\b{_PP_ORDINAL}s\b|'
    rf'\b(?:{_PP_NUMBER_WORD}|\d+)[\s-]+{_PP_ORDINAL}\b(?![\s-]+part(?:y|ies)\b)|'
    rf'\ban?\s+{_PP_ORDINAL}\s+of\b|'
    r'(?<![\d/])\d{1,3}\s*/\s*\d{1,3}(?![\d/])|'
    # "60:40" but not 1:1, a clock time or an alloy; "60-40 basis"
    r'(?<![\d:.])(?!1\s*:\s*1\b)(?!(?:[01]?\d|2[0-3]):[0-5]\d\b)'
    r'\d{1,3}\s*:\s*\d{1,3}\b(?!\s+(?:solder|alloy|tin|blend|mix)\b)|'
    rf'\b(?!(?:1|one)[\s-]+to[\s-]+(?:1|one)\b)(?:\d{{1,3}}|{_PP_NUMBER_WORD})'
    rf'(?:\s*[-\u2013]\s*|[\s-]+to[\s-]+)(?:\d{{1,3}}|{_PP_NUMBER_WORD})\s+'
    r'(?:basis(?!\s+points?)|split|allocation|proportions?)\b|'
    r'(?<![\d.])0?\.\d+\s+(?:of|times)\b|\b(?:at|by)\s+(?:a\s+)?0?\.\d+|'
    # "at the rate in Schedule B" is not shown to be the whole
    r'\b(?:at|in|by)\s+(?:an?|the)\s+(?:\w+\s+){0,2}?'
    r'(?:rate|proportion|fraction|percentage|factor)\b'
    r'(?!\s+(?:of|equal\s+to)\s+(?:100\s*(?:%|per\s?cent)|(?:one\s+)?hundred\s+per\s?cent))|'
    # "the first $10,000", "above ten thousand" but not "the first 90 days"
    r'\b(?:first|next|last|initial|exceed\w*|in\s+excess\s+of|above|over|beyond|more\s+than|'
    r'below|under|at|by|to|amount\s+of)\s+(?:the\s+(?:first\s+)?)?'
    rf'{_PP_CURRENCY}\s*\d|'
    r'\b(?:first|exceed\w*|in\s+excess\s+of|above|over|beyond|more\s+than)\s+'
    rf'(?:\d[\d,.]*|{_PP_NUMBER_WORD}(?:[\s-]+{_PP_NUMBER_WORD})*)\b'
    r'(?!\s*(?:\(\d+\)\s*)?(?:(?:business|calendar|working)\s+)?(?:days?|weeks?|months?|years?)\b)|'
    # "$10,000 of increases", "40 cents of each dollar"
    rf'{_PP_CURRENCY}\s*\d[\d,.]*\s+(?:of|for|towards?)\b|\bcents\s+(?:of|on|per|for)\b',
    re.I,
)
# Customer takes less than the whole increase, or takes it only conditionally.
_PP_PARTIAL_RECOVERY_RE = re.compile(
    r'(?<!\beach )(?<!\bper )(?<!\bevery )\bpart\b(?!\s+(?:numbers?|prices?|costs?|types?)\b)|'
    r'\b(?:portion|partial\w*|(?:some|most|certain|majority|bulk|remainder|balance)\s+of|'
    r'(?:its|customer\'s)\s+(?:\w+\s+)?share|'
    r'share\s+of|pro[\s-]rata|only|net\s+of|minus|less(?!\s+than)|deductible|de\s+minimis|'
    r'approv\w+|consent\w*|agree[sd]?(?!\s+(?:that|to)\b)|discretion|ratio|'
    r'customer\'s\s+(?:sole\s+)?(?:option|election|choice)|'
    r'(?:decided|determined|set|selected|chosen|fixed|negotiated|accepted)\s+by\s+'
    r'(?:the\s+)?(?:customer|buyer|purchaser|parties)|'
    r'(?:customer|buyer|purchaser)\s+(?:decides|determines|selects|chooses|elects|accepts)|'
    r'basis\s+points?|to\s+the\s+extent|(?:so|as)\s+long\s+as|until|'
    r'when\s+customer|provided(?!\s+(?:in|by|under|for|herein)\b))\b',
    re.I,
)
# "at Manufacturer's election" is neutral alone; it matters before "waived".
_PP_SUPPLIER_ELECTION = (
    r'(?:(?:at|in|by|upon)\s+(?:the\s+)?(?:'
    r'(?:manufacturer|supplier|seller|contractor)\'s\s+(?:sole\s+|own\s+)?'
    r'(?:election|option|choice|discretion)|'
    r'(?:sole\s+)?(?:election|option|choice|discretion)\s+of\s+(?:the\s+)?'
    r'(?:manufacturer|supplier|seller|contractor))\s*,?\s*)'
)
# The increase may go somewhere other than Customer.
_PP_ALTERNATIVE_RE = re.compile(
    rf'\bor\b\s*,?\s*{_PP_SUPPLIER_ELECTION}?(?:(?:shall|will|may|to|be|is|are|otherwise|instead|partly)\s+)*'
    r'(?:absorb\w*|retain\w*|bear|borne|shared?|split|waived?|written\s+off)\b|'
    r'\b(?:customer|buyer|purchaser)\s+(?:and/)?or\s+(?:(?:to|by)\s+)?(?:the\s+)?'
    r'(?:manufacturer|supplier|seller|contractor)\b(?!\'s)|'
    r'\beither\s+(?:party|manufacturer|supplier|seller|customer|buyer)\b|\balternatively\b|'
    r'\b(?:shared|split|divided|apportioned)\b',
    re.I,
)
# The same alternative after a comma, where the clause split removed the "or".
_PP_WAIVED_FRAGMENT_RE = re.compile(
    rf'^{_PP_SUPPLIER_ELECTION}?(?:be\s+)?(?:absorbed|waived|written\s+off)\b', re.I,
)
# Manufacturer keeps some of the cost: "Manufacturer shall absorb <object>".
_PP_SUPPLIER_KEEPS_RE = re.compile(
    _PP_SUPPLIER + r'\s+(?:(?:shall|will|must|may|agrees?\s+to|elects?\s+to)\s+)*(?:\w+ly\s+)?'
    r'(?:(?P<keeps>absorbs?|covers?|assumes?|waives?|forgoes?|forego|'
    r'(?:be|is)\s+responsible\s+for)|(?P<pays>pays?|retains?|funds?|contributes?|credits?))\s+'
    r'(?P<object>[^;]+)',
    re.I,
)
# "... is absorbed by Manufacturer". Without a verb or conjunction the words only
# describe what Customer reimburses ("increases borne by Manufacturer").
_PP_KEPT_BY_SUPPLIER_RE = re.compile(
    r'(?:^|(?<!\bthat )(?<!\bwhich )\b(?:or|and|be|is|are|partly)\s+)(?:\w+ly\s+)?'
    r'(?:absorbed|borne|retained|assumed)\s+by\s+(?:the\s+)?'
    r'(?:manufacturer|supplier|seller|contractor)\b|'
    r'\b(?:remains?|stays?|rests?)\s+with\s+(?:the\s+)?'
    r'(?:manufacturer|supplier|seller|contractor)\b|'
    r'\bfor\s+(?:manufacturer|supplier|seller|contractor)\'s\s+(?:own\s+)?account\b',
    re.I,
)
# Labor or freight Manufacturer pays: "pay all freight costs", "fund labor", or
# "freight costs shall be paid by Manufacturer". Other paid costs are not read here.
_PP_SUPPLIER_PAYS_RE = re.compile(
    _PP_SUPPLIER + r'\s+(?:(?:shall|will|must|may|agrees?\s+to|elects?\s+to)\s+)*(?:\w+ly\s+)?'
    r'(?:pays?|funds?|reimburses?)\s+(?:(?:the\s+)?(?:customer|buyer|purchaser)\s+)?(?:for\s+)?'
    r'(?P<object>[^;]+)',
    re.I,
)
_PP_PAID_BY_SUPPLIER_RE = re.compile(
    r'\s+(?:(?:shall|will|must|may)\s+be|is|are)\s+(?:\w+ly\s+)?(?:paid|funded|reimbursed)\s+'
    r'by\s+(?:the\s+)?(?:manufacturer|supplier|seller|contractor)\b',
    re.I,
)
# "freight", "labor and freight costs", but not "freight carriers".
_PP_LABOR_FREIGHT_RE = re.compile(
    r'\b(?P<kind>labou?r|freight)(?:\s+(?:costs?|charges?|surcharges?|fees?|expenses?)\b|'
    r'(?=\s*(?:$|[.,)]|(?:and|or|for|on|of|in|to|from|at|by|during|under|incurred|reimbursed)\b)))',
    re.I,
)
# "the cost of" before the labor or freight it describes.
_PP_COST_OF_RE = re.compile(
    r'^\s*(?:(?:all|any|the)\s+)*(?:costs?|charges?|expenses?)\s+(?:of|for)\s+', re.I,
)
# Customer makes Manufacturer whole for what it paid. "Customer shall pay freight"
# is a separate allocation, so only reimbursement wording counts.
_PP_REIMBURSED_TAIL_RE = re.compile(
    r'^\s*(?:(?:that|which|is|are|shall|will|to|be|fully|incurred|and)\s+)*'
    r'(?:reimbursed\s+by\s+(?:the\s+)?customer|at\s+(?:the\s+)?customer\'s\s+(?:sole\s+)?'
    r'(?:cost|expense)|for\s+(?:the\s+)?customer\'s\s+account)\b',
    re.I,
)
_PP_BILLED_TAIL_RE = re.compile(
    r'(?:^|\band\s+)(?:manufacturer\s+)?(?:(?:shall|will|may)\s+)?(?:'
    r'(?:invoice|charge|bill)\s+(?:the\s+)?customer\s+for\s+(?P<billed>[^;]+)|'
    r'recover\s+(?P<recovered>[^;]+?)\s+from\s+(?:the\s+)?customer\b)',
    re.I,
)
_PP_CUSTOMER_REIMBURSES_RE = re.compile(
    _PP_CUSTOMER + r'\s+(?:shall|will|must)\s+(?:\w+ly\s+)?reimburse\s+'
    r'(?P<object>[^;]+)|'
    r'^(?P<subject>[^;]+?)\s+(?:shall|will|must)\s+be\s+(?:\w+ly\s+)?'
    r'(?:reimbursed\s+by|passed\s+through\s+to)\s+(?:the\s+)?customer\b',
    re.I,
)
# The object is everything just paid: "such costs", "them", or no object at all.
_PP_SAME_COST_RE = re.compile(
    r'^\s*(?:(?:the\s+)?manufacturer\b\s*)?(?:for\s+)?(?:all\s+)?(?:(?:of\s+)?'
    r'(?:(?:such|those|these|the\s+same)(?:\s+(?:costs?|charges?|expenses?|amounts?|payments?))?|'
    r'them|it)\b)?\s*(?:in\s+full\b)?\s*(?:(?:within|promptly|upon|on|under|monthly)\b.*|\.?)$',
    re.I | re.S,
)
# Words that do not narrow a cost; any other word leaves the recovery unproved.
_PP_NEUTRAL_COST_WORDS = frozenset(
    'all any the a an of for and or to by in such its full amount manufacturer supplier seller '
    'contractor cost costs charge charges surcharge surcharges fee fees expense expenses actual '
    'actually documented reasonable applicable related that which is are paid incurred invoiced '
    'within days day receipt invoice upon monthly labor labour freight those these same'.split()
)
# "The parties shall share increases", "increases shall be split equally".
_PP_COST_SHARED_RE = re.compile(
    r'\b(?:shall|will|must|may)\s+(?:\w+ly\s+)?(?:share|split|divide|apportion)\s+'
    r'(?P<object>[^;]+)|'
    r'^(?P<shared>[^;]*?)\b(?:be|is|are)\s+(?:\w+ly\s+)?(?:shared|split|divided|apportioned)\b',
    re.I,
)
_PP_KEPT_SHARE_RE = re.compile(
    r'\b(?:balance|remainder|rest|difference|shortfall|portion|share)\b', re.I,
)
# Costs the playbook topic covers: component, material, labor and freight.
_PP_TOPIC_COST_RE = re.compile(
    r'\b(?:increases?|costs?|prices?|surcharges?|labou?r|freight|it|them|these|those)\b', re.I,
)
# Customer controls how much, or whether, it pays.
_PP_CUSTOMER_DECIDES_RE = re.compile(
    _PP_CUSTOMER + r'\s+(?:(?:shall|will|must|may|can)\s+)?(?:\w+ly\s+)?'
    r'(?:decide|determine|set|select|choose|fix|establish|negotiate|approve|reject|refuse|'
    r'decline|veto|limit|reduce)s?\s+(?:on\s+|upon\s+|whether\s+|to\s+(?:pay|accept)\s+)*'
    r'(?P<object>[^;]+)|'
    r'^(?P<decided>[^;]*?)\b(?:shall|will|must|may|is|are)\s+(?:to\s+)?be\s+(?:\w+ly\s+)?'
    r'(?:decided|determined|set|selected|chosen|fixed|negotiated|agreed)'
    r'(?:\s+(?:by\s+(?:the\s+)?(?:customer|buyer|purchaser|parties)|between\s+the\s+parties)\b)',
    re.I,
)
_PP_DECIDED_AMOUNT_RE = re.compile(
    r'\b(?:amounts?|share|portion|percentage|rate|how\s+much|increases?|adjustments?|'
    r'pass[\s-]+through|recovery|reimbursement|surcharges?|prices?|pricing|'
    r'(?:allowable|reimbursable|recoverable|applicable|eligible|adjusted|revised|component|'
    r'material|labou?r|freight)\s+(?:costs?|charges?)|'
    r'it|them|these|those)\b',
    re.I,
)
# What Customer charges its own buyers is not what it pays Manufacturer.
_PP_CUSTOMER_OWN_PRICE_RE = re.compile(
    r'\b(?:(?:its|customer\'s)\s+(?:own\s+)?(?:\w+\s+)?|(?:resale|retail)\s+)'
    r'(?:prices?|pricing|costs?|charges?)\b',
    re.I,
)
_PP_DEDUCTIBLE_RE = re.compile(r'\b(?:deductible|de\s+minimis)\b', re.I)
_PP_RECOVERY_WORD_RE = re.compile(
    r'\b(?:increases?|pass(?:ed)?[\s-]+through|recover\w*|reimburs\w*|share|portion)\b', re.I,
)
# A duty to tell Customer about increases says nothing about who pays them.
_PP_NOTICE_DUTY_RE = re.compile(
    _PP_SUPPLIER + r'\s+(?:shall|will|must|may)\s+(?:\w+ly\s+)?(?:notify|document|report|'
    r'(?:give|provide|submit|deliver|send|keep|maintain)\s+(?:\w+\s+){0,3}?'
    r'(?:notice|evidence|documentation|reports?|records?|details?))\b',
    re.I,
)
_PP_APPROVAL_REQUIRED_RE = re.compile(
    r'\b(?:approval|consent)\s+(?:is|are|shall|must|will)\b', re.I,
)
# What is passed through, read from the head of each listed item, so "savings
# from cost changes" is savings and "costs" in a modifier does not count.
_PP_PASS_THROUGH_RE = re.compile(r'\bpass(?:ed)?\s+through\s+to\s+customer\b', re.I)
_PP_PASS_THROUGH_AUX_RE = re.compile(
    r'\s*(?:\b(?:shall|will|must|may|is|are|to|be|not|\w+ly)\b\s*)+$', re.I,
)
_PP_PREDICATE_RE = re.compile(r'\b(?:shall|will|must|may)\s+\w+', re.I)
_PP_WHOLE_OF_RE = re.compile(
    r'^\s*(?:all|any|each|100\s*%|(?:one\s+)?hundred\s+per\s?cent(?:\s*\(100\s*%\))?|'
    r'(?:the\s+)?(?:full|entire|total)\s+(?:amount|value|cost))\s+of\s+',
    re.I,
)
_PP_MODIFIER_RE = re.compile(
    r'\b(?:from|of|in|on|to|for|by|with|net|due|after|during|following|under|upon|'
    r'resulting|arising|attributable|caused|related|that|which)\b',
    re.I,
)
_PP_SAVINGS_RE = re.compile(
    r'\b(?:savings?|reductions?|reduced|decreas\w+|rebates?|discounts?|credits?|'
    r'refunds?|lower|downward|favou?r(?:able)?|avoided)\b',
    re.I,
)
_PP_INCREASE_RE = re.compile(
    r'\bincreases?\b|\bsurcharges?\b|\bupward\b|'
    r'\b(?:increased|additional|incremental|higher|excess|extra)\s+(?:\w+\s+){0,4}?'
    r'(?:costs?|prices?|charges?|expenses?)\b',
    re.I,
)
_PP_SYMMETRIC_CHANGE_RE = re.compile(
    r'\b(?:cost|price)\s+changes?\b|\bchanges?\s+(?:in|to)\b', re.I,
)
_PP_ITEM_SPLIT_RE = re.compile(
    r',|&|\b(?:and|or|plus|as\s+well\s+as|together\s+with|along\s+with|in\s+addition\s+to)\b',
    re.I,
)
# "savings, rather than increases," names what is not passed through.
_PP_EXCLUDED_ITEM_RE = re.compile(
    r'\b(?:rather\s+than|instead\s+of|but\s+not|excluding|other\s+than)\b[^,]*', re.I,
)
# What is taken off a bill, and everything describing it, is not recovered.
_PP_CREDIT_TAIL_RE = re.compile(
    r'\b(?:net\s+of|less(?!\s+than)|minus|(?:reduced|decreased|offset)\s+by|'
    r'after\s+(?:deduct\w*|credit\w*))\b.*|'
    r'\b(?:savings?|reductions?|rebates?|discounts?|credits?|refunds?)\s+(?:\w+\s+)?'
    r'(?:from|on|of|in|for|arising|resulting|attributable|caused|related)\b.*',
    re.I | re.S,
)
# "savings from cost increases" is savings: everything describing the savings goes
# with them. A joined item ("savings and increases", "reductions in X and
# increases in Y") is a separate item and stays.
_PP_ADJUST_SAVINGS_RE = re.compile(
    r'\b(?:reductions?|decreases?)\s+(?:in|to|of|on)\b.*?'
    r'(?=(?:,|\band\b|\bor\b)\s*(?:\w+\s+){0,3}increases?\b|\band\s+to\s|$)|'
    r'\b(?:(?:savings?|rebates?|discounts?|credits?|refunds?)\s+'
    r'(?!(?:and|or|plus|as\s+well\s+as|together\s+with|along\s+with|in\s+addition\s+to)\b)|'
    r'avoided\s).*?(?=\band\s+to\s|$)',
    re.I | re.S,
)
_PP_COST_NOUN_RE = re.compile(r'\b(?:costs?|prices?|pricing|charges?|surcharges?)\b', re.I)


def _sentence_matches_pp_topic(sentence, topic):
    """True when ``sentence`` matches a pricing/payment topic's match terms."""
    if (
        str(topic.get('id') or '') == 'payment_timing'
        and not _PP_PAYMENT_CONTEXT_RE.search(_pp_mask_payment_triggers(sentence))
    ):
        return False
    groups = topic.get('matchAllGroups')
    if groups:
        return all(
            any(_phrase_matches_pp(sentence, term) for term in group)
            for group in groups
            if group
        )
    terms = topic.get('match') or []
    if any(_phrase_matches_pp(sentence, term) for term in terms):
        return True
    return (
        str(topic.get('id') or '') == 'payment_timing'
        and _pp_extended_payment_window(sentence)
    )


def _pp_payment_right_negated(sentence):
    """True when withhold / set-off / offset / deduction rights are negated."""
    match_text = _normalize_apostrophes(sentence)
    return any(
        pattern.search(match_text) for pattern in _PP_PAYMENT_RIGHT_NEGATION_RES
    )


def _pp_customer_right_prohibited(clause):
    """True when an unconditional withhold / set-off ban binds Customer."""
    return (
        any(pattern.search(clause) for pattern in _PP_CUSTOMER_PROHIBITION_RES)
        and not _PP_PROHIBITION_CONDITION_RE.search(clause)
    )


def _pp_setoff_carveout(sentence):
    """True when a no-set-off prohibition is qualified by an exception."""
    match_text = _normalize_apostrophes(sentence)
    return bool(_PP_SETOFF_CARVEOUT_RE.search(match_text))


def _pp_mask_payment_triggers(text):
    """Blank out payment events that only start a clock, keeping offsets."""
    return _PP_PAYMENT_TRIGGER_RE.sub(
        lambda match: ' ' * len(match.group(0)), _normalize_apostrophes(text),
    )


def _pp_mask_dispute_modifiers(text):
    """Blank out dispute words that only describe an invoice, keeping offsets."""
    return _PP_DISPUTE_MODIFIER_RE.sub(
        lambda match: match.group(0) if match.group('action') else ' ' * len(match.group(0)),
        text,
    )


def _pp_window_governs_payment(clause, start):
    """True when the time window at ``start`` is a deadline for paying.

    The nearest action before the window governs it. A window that opens its
    clause is governed by the first action after it.
    """
    governor = None
    text = _pp_mask_dispute_modifiers(_pp_mask_payment_triggers(clause))
    for match in _PP_WINDOW_ACTION_RE.finditer(text):
        if match.start() >= start and governor:
            break
        kind = str(match.lastgroup)
        if governor is None or kind != 'weak_pay':
            governor = kind.removeprefix('weak_')
    return governor == 'pay'


def _pp_extended_payment_window(sentence):
    """True when a payment-due window is longer than forty-five days."""
    return any(
        (match.group('spoken') or int(match.group('num')) > 45)
        and _pp_window_governs_payment(clause, match.start())
        for clause in _pp_clauses(sentence)
        for match in _PP_EXTENDED_PAYMENT_RE.finditer(clause)
    )


def _pp_phrase_governs_payment(clause, phrase):
    """True when a duration phrase in ``clause`` is a deadline for paying."""
    return any(
        _pp_window_governs_payment(clause, match.start())
        for match in re.finditer(r'\b' + re.escape(phrase) + r'\b', clause, re.I)
    )


def _pp_right_is_live(clause, phrase):
    """True when ``phrase`` in ``clause`` leaves Customer a withholding right.

    The right must not be Manufacturer's own and must not be denied. Each
    "may withhold" is judged where it stands, so it survives beside a set-off
    ban; other phrases are also cleared by a ban in the same clause.
    """
    for match in re.finditer(r'\b' + re.escape(phrase) + r'\b', clause, re.I):
        before = clause[:match.start()]
        if _PP_DENIED_RIGHT_RE.search(before):
            continue
        if phrase.startswith('may ') or re.search(r'\bmay\s+$', before, re.I):
            holders = list(_PP_SUPPLIER_SUBJECT_RE.finditer(clause, 0, match.end()))
            if holders and not re.search(
                _PP_CUSTOMER + r'\b', clause[holders[-1].end():match.start()], re.I,
            ):
                continue
            return True
        if not _pp_payment_right_negated(clause) and not _PP_SUPPLIER_HAS_RIGHT_RE.search(before):
            return True
    return False


def _pp_has_exposure(sentence, topic_id):
    """True when the sentence matches an exposure pattern for ``topic_id``."""
    phrases = _PP_EXPOSURE_PHRASES.get(topic_id) or ()
    if topic_id != 'payment_timing':
        return any(_phrase_matches_pp(sentence, phrase) for phrase in phrases)
    if _pp_setoff_carveout(sentence) or _pp_extended_payment_window(sentence):
        return True
    clauses = _pp_clauses(sentence)
    for phrase in phrases:
        if phrase in _PP_PAYMENT_RIGHT_EXPOSURE:
            if any(_pp_right_is_live(clause, phrase) for clause in clauses):
                return True
            continue
        if _phrase_matches_pp(sentence, phrase):
            if phrase.startswith('net ') or any(
                _pp_phrase_governs_payment(clause, phrase)
                for clause in clauses
            ):
                return True
    return False


def _pp_clauses(sentence):
    """Split a sentence into clauses for scoped CRA-04 protection matching.

    Split on semicolons, comma-plus-conjunction, and bare conjunctions that
    introduce a new obligation subject. Object lists such as ``taxes and
    duties`` stay one clause, while ``..., and Manufacturer shall bear
    tariffs`` still splits so invoice-payment language does not protect the
    tariff topic.
    """
    text = _normalize_apostrophes(sentence)
    parts = _PP_CLAUSE_SPLIT_RE.split(text)
    return [part.strip() for part in parts if part.strip()]


def _pp_interest_waived(sentence):
    """True when late-payment interest is waived or otherwise negated."""
    match_text = _normalize_apostrophes(sentence)
    return any(pattern.search(match_text) for pattern in _PP_INTEREST_WAIVER_RES)


def _pp_has_protection(sentence, topic_id):
    """True when the sentence matches a protection pattern for ``topic_id``.

    Tariff and component-cost ``Customer shall pay/bear`` hits are scoped to
    the clause that actually allocates tariffs or cost changes, so invoice
    payment language is not treated as pricing protection.
    """
    phrases = _PP_PROTECTION_PHRASES.get(topic_id) or ()
    if topic_id == 'payment_timing':
        clauses = _pp_clauses(sentence)
        for phrase in phrases:
            if not _phrase_matches_pp(sentence, phrase):
                continue
            if phrase in _PP_INTEREST_PROTECTION and _pp_interest_waived(sentence):
                continue
            if phrase in _PP_TIMING_DURATION_PROTECTION:
                if not any(_pp_phrase_governs_payment(clause, phrase) for clause in clauses):
                    continue
            return True
        return False

    clauses = _pp_clauses(sentence)
    for phrase in phrases:
        if not _phrase_matches_pp(sentence, phrase):
            continue
        if topic_id == 'tariffs_duties':
            if any(
                _phrase_matches_pp(clause, phrase)
                and _PP_TARIFF_SCOPE_RE.search(clause)
                for clause in clauses
            ):
                return True
            continue
        if (
            topic_id == 'component_cost_change'
            and phrase in _PP_CUSTOMER_PAY_PROTECTION
        ):
            if any(
                _phrase_matches_pp(clause, phrase)
                and _pp_allocates_cost_change(clause)
                and not _pp_recovery_partial(clauses, index)
                for index, clause in enumerate(clauses)
            ):
                return True
            continue
        if topic_id == 'component_cost_change' and phrase in (
            'passed through to Customer', 'pass through to Customer',
        ):
            if any(
                _pp_passes_through_increase(clause)
                and not _pp_recovery_partial(clauses, index)
                for index, clause in enumerate(clauses)
            ):
                return True
            continue
        if (
            topic_id == 'component_cost_change'
            and phrase in _PP_MANUFACTURER_ADJUST_PROTECTION
        ):
            if any(
                _phrase_matches_pp(clause, phrase)
                and _PP_PRICE_ADJUST_SCOPE_RE.search(clause)
                and _pp_adjusts_for_increase(clause)
                and not _pp_recovery_partial(clauses, index)
                for index, clause in enumerate(clauses)
            ):
                return True
            continue
        return True
    return False


def _pp_allocates_cost_change(clause):
    """True when a Customer pay/bear clause covers a cost change, not a credit."""
    owed = _PP_CREDIT_TAIL_RE.sub('', clause)
    return bool(
        _PP_COST_CHANGE_SCOPE_RE.search(owed)
        and (_PP_INCREASE_RE.search(owed) or not _PP_SAVINGS_RE.search(owed))
    )


def _pp_adjusts_for_increase(clause):
    """True when a price adjustment is not for savings alone."""
    return bool(
        not _PP_SAVINGS_RE.search(clause)
        or _PP_INCREASE_RE.search(_PP_ADJUST_SAVINGS_RE.sub('', clause))
    )


def _pp_object_head(text):
    """The leading noun phrase of ``text``, before any modifier."""
    return _PP_MODIFIER_RE.split(text, maxsplit=1)[0]


def _pp_unrelated_operation(clause, text):
    """True when ``text``, a cost or amount in ``clause``, is an independent item.

    The first part of the noun phrase that names an operation or a covered cost
    decides: "freight costs for delivery" is freight and "costs of storage" is
    storage. A clause that mentions increases is never independent.
    """
    if _PP_INCREASE_RE.search(clause):
        return False
    start = 0
    for modifier in [*_PP_MODIFIER_RE.finditer(text), None]:
        part = text[start:modifier.start() if modifier else len(text)]
        if _PP_COVERED_COST_RE.search(part):
            return False
        if _PP_INDEPENDENT_OPERATION_RE.search(part):
            return True
        if re.search(rf'\b{_PP_OPERATION}\b', part, re.I):
            return not _PP_ANY_COST_RE.search(part)
        if modifier is None or not _PP_DESCRIBES_RE.search(modifier.group(0)):
            return False
        start = modifier.end()
    return False


def _pp_supplier_keeps_cost(clause):
    """True when ``clause`` leaves Manufacturer some of the cost."""
    for match in _PP_SUPPLIER_KEEPS_RE.finditer(clause):
        head = _pp_object_head(match.group('object'))
        if _PP_SAVINGS_RE.search(head) and not _PP_INCREASE_RE.search(head):
            continue
        if _pp_unrelated_operation(clause, match.group('object')):
            continue
        if (
            _PP_KEPT_SHARE_RE.search(head)
            or _PP_SHARE_RE.search(match.group('object'))
            or (match.group('keeps') and _PP_TOPIC_COST_RE.search(head))
        ):
            return True
    for match in _PP_COST_SHARED_RE.finditer(clause):
        shared = match.group('object') or match.group('shared') or ''
        head = _pp_object_head(shared)
        if _pp_unrelated_operation(clause, shared):
            continue
        if _PP_TOPIC_COST_RE.search(head) and (
            _PP_INCREASE_RE.search(head) or not _PP_SAVINGS_RE.search(head)
        ):
            return True
    kept = _PP_KEPT_BY_SUPPLIER_RE.search(clause)
    if not kept:
        return False
    subject = clause[:kept.start()]
    if _PP_SAVINGS_RE.search(subject) and not _PP_INCREASE_RE.search(subject):
        return False
    if _pp_unrelated_operation(clause, subject):
        return False
    return not subject.strip() or any(
        pattern.search(subject)
        for pattern in (_PP_TOPIC_COST_RE, _PP_KEPT_SHARE_RE, _PP_SHARE_RE)
    )


def _pp_labor_freight(text):
    """Labor and freight costs ``text`` itself names, with each match."""
    text = _PP_COST_OF_RE.sub('', _PP_WHOLE_OF_RE.sub('', text))
    head = _pp_object_head(text)
    if _PP_SAVINGS_RE.search(head) and not _PP_INCREASE_RE.search(head):
        return '', []
    return text, [m for m in _PP_LABOR_FREIGHT_RE.finditer(text) if m.start() < len(head)]


def _pp_narrowing_words(text):
    """Words in ``text`` that may narrow the cost it names."""
    return {
        word for word in re.findall(r"[a-z][\w'-]*", text.lower())
        if word not in _PP_NEUTRAL_COST_WORDS
    }


def _pp_reimburses(recovered, paid):
    """True when ``recovered`` is all of the labor and freight in ``paid``."""
    if any(
        pattern.search(recovered)
        for pattern in (_PP_SHARE_RE, _PP_PARTIAL_RECOVERY_RE, _PP_ALTERNATIVE_RE)
    ):
        return False
    if _PP_SAME_COST_RE.search(recovered):
        return True
    # In a list, only an item that names its own cost, and no increase, counts.
    items = [
        item for item in _PP_ITEM_SPLIT_RE.split(recovered)
        if not _PP_INCREASE_RE.search(recovered)
        or (_PP_COST_NOUN_RE.search(item) and not _PP_INCREASE_RE.search(item))
    ]
    if re.search(r'\bincreases?\s+(?:in|of|to)\b', recovered, re.I):
        return False
    narrowed = _pp_narrowing_words(paid)
    kinds = set()
    for item in items:
        words = _pp_narrowing_words(item)
        if not words or (narrowed and narrowed <= words):
            kinds.update(m.group('kind')[0].lower() for m in _PP_LABOR_FREIGHT_RE.finditer(item))
    return {m.group('kind')[0].lower() for m in _PP_LABOR_FREIGHT_RE.finditer(paid)} <= kinds


def _pp_supplier_pays_labor_freight(clauses):
    """True when Manufacturer pays labor or freight that Customer does not repay."""
    for index, clause in enumerate(clauses):
        # "Customer shall reimburse all amounts Manufacturer pays for freight" is repaid.
        payments = [
            match.group('object') for match in _PP_SUPPLIER_PAYS_RE.finditer(clause)
            if not re.search(
                _PP_CUSTOMER + r'\s+(?:shall|will|must)\s+(?:\w+ly\s+)?reimburse\b'
                r'(?:(?!\band\b)[^,;])*$',
                clause[:match.start()], re.I,
            )
        ]
        passive = _PP_PAID_BY_SUPPLIER_RE.search(clause)
        if passive:
            subject = clause[:passive.start()]
            predicates = list(_PP_PREDICATE_RE.finditer(subject))
            if predicates:
                # An earlier promise shares the clause; only the last item is paid.
                subject = re.split(r'\band\b', subject[predicates[-1].end():], flags=re.I)[-1]
            if not re.search(r'\b(?:that|which)\s*$', subject, re.I):
                payments.append(subject + clause[passive.end():])
        for payment in payments:
            text, costs = _pp_labor_freight(payment)
            if not costs:
                continue
            paid, tail = text[:costs[-1].end()], text[costs[-1].end():]
            billed = _PP_BILLED_TAIL_RE.search(tail)
            recovered = [billed.group('billed') or billed.group('recovered')] if billed else []
            for position, other in enumerate(clauses):
                match = _PP_CUSTOMER_REIMBURSES_RE.search(other)
                if match:
                    recovered.append(match.group('object') or match.group('subject'))
                elif position == index + 1:
                    billed = _PP_BILLED_TAIL_RE.match(other)
                    if billed:
                        recovered.append(billed.group('billed') or billed.group('recovered'))
            if not _PP_REIMBURSED_TAIL_RE.search(tail) and not any(
                _pp_reimburses(item, paid) for item in recovered
            ):
                return True
    return False


def _pp_customer_decides_amount(clause):
    """True when ``clause`` lets Customer set or refuse what it pays."""
    for match in _PP_CUSTOMER_DECIDES_RE.finditer(clause):
        decided = match.group('object') or match.group('decided') or ''
        head = _pp_object_head(decided)
        if (
            _PP_DECIDED_AMOUNT_RE.search(head)
            and not _PP_CUSTOMER_OWN_PRICE_RE.search(head)
            and not _pp_unrelated_operation(clause, decided)
        ):
            return True
    return False


def _pp_recovery_partial(clauses, index):
    """True when the recovery in ``clauses[index]`` is not shown to be full.

    Every cost-change route to a commitment uses this check. The recovery's own
    clause must state no share, condition or alternative payer, and no other
    clause may leave Manufacturer part of the cost, set a deductible, give
    Customer control of the amount, or state a share of the recovery. A later
    clause also counts when it is a fragment of the same promise ("but only at
    50%"), refers back to the recovery, or requires an approval.
    """
    own = clauses[index]
    if any(
        pattern.search(own)
        for pattern in (_PP_SHARE_RE, _PP_PARTIAL_RECOVERY_RE, _PP_ALTERNATIVE_RE)
    ):
        return True
    # "Manufacturer or Customer shall bear" splits before "Customer shall".
    if index and re.search(_PP_SUPPLIER + r'$', clauses[index - 1], re.I):
        return True
    if _pp_supplier_pays_labor_freight(clauses) or any(
        _pp_supplier_keeps_cost(clause)
        or _pp_customer_decides_amount(clause)
        for clause in clauses
    ):
        return True
    for position, other in enumerate(clauses):
        if position == index:
            continue
        if _PP_DEDUCTIBLE_RE.search(other) or (
            _PP_SHARE_RE.search(other)
            and _PP_RECOVERY_WORD_RE.search(other)
            and not _PP_NOTICE_DUTY_RE.search(other)
        ):
            return True
        if position > index and (
            _PP_APPROVAL_REQUIRED_RE.search(other)
            or _PP_WAIVED_FRAGMENT_RE.search(other)
            or (
                (_PP_SHARE_RE.search(other) or _PP_PARTIAL_RECOVERY_RE.search(other))
                and (
                    not re.search(r'\b(?:shall|will|must|may|is|are|has|have)\b', other, re.I)
                    or re.search(r'\b(?:it|this|that|these|those|such)\b', other, re.I)
                )
            )
        ):
            return True
    return False


def _pp_passes_through_increase(clause):
    """True when any pass-through to Customer in ``clause`` covers increases."""
    matches = list(_PP_PASS_THROUGH_RE.finditer(clause))
    for index, match in enumerate(matches):
        start = matches[index - 1].end() if index else 0
        end = matches[index + 1].start() if index + 1 < len(matches) else len(clause)
        if _pp_passed_object_is_increase(clause[start:match.start()], clause[match.end():end]):
            return True
    return False


def _pp_passed_object_is_increase(before, after):
    """True when the object of one pass-through predicate includes increases."""
    passed = _PP_PASS_THROUGH_AUX_RE.sub('', before)
    if not passed.strip() or re.search(_PP_SUPPLIER + r'\s*$', passed, re.I):
        # Active voice: "Manufacturer shall pass through to Customer <object>".
        passed = after
    else:
        # Drop an earlier predicate that shares the clause, unless it sits in a
        # relative clause describing the object ("increases that ... may incur").
        predicates = list(_PP_PREDICATE_RE.finditer(passed))
        if predicates and not re.search(
            r'\b(?:that|which)\b', passed[:predicates[0].start()], re.I,
        ):
            passed = re.split(r'\band\b', passed[predicates[-1].end():], flags=re.I)[-1]
    passed = re.sub(r'^.*?\bagrees?\s+that\b', '', passed, flags=re.I | re.S)
    passed = _PP_EXCLUDED_ITEM_RE.sub('', passed)
    if not _PP_COST_NOUN_RE.search(passed):
        return False
    for item in _PP_ITEM_SPLIT_RE.split(passed):
        item = _PP_WHOLE_OF_RE.sub('', item)
        head = _PP_MODIFIER_RE.split(item, maxsplit=1)[0]
        if _PP_SAVINGS_RE.search(head):
            if len(head) < len(item):
                # "rebates from increases and price changes": what follows may
                # only describe the rebates, so it proves nothing.
                return False
            continue
        if _PP_INCREASE_RE.search(head):
            return True
        change = _PP_SYMMETRIC_CHANGE_RE.search(item)
        if change and change.start() < len(head) and not _PP_SAVINGS_RE.search(item):
            return True
    return False


def _pp_caps_only_metrics(clause):
    """True when every cap word in ``clause`` limits a named operational metric.

    Each joined part is read alone, so a metric clears its own cap and not a
    second one ("... and annual maximum is ten thousand"). A part that opens with
    a verb goes on describing the metric before it.
    """
    metric = False
    for part in re.split(r',|\b(?:and|or)\b', clause):
        part = part.strip()
        spans = [match.span() for match in _PP_METRIC_LIMIT_RE.finditer(part)]
        metric = metric and not re.search(r'\S\s+(?:shall|will|must|may|is|are|has|have)\b', part)
        for cap in _PP_LIMIT_RE.finditer(part):
            before = part[:cap.start()]
            if any(start <= cap.start() < end for start, end in spans):
                continue
            # "maximum storage capacity is limited to a maximum of 500"
            if (metric or any(end <= cap.start() for _, end in spans)) and (
                re.match(r'limited|not', cap.group(0), re.I)
                or re.search(r'\b(?:limited\s+to|exceed)\s+(?:an?\s+|the\s+)?$', before, re.I)
            ):
                continue
            return False
        metric = metric or bool(spans)
    return bool(_PP_METRIC_LIMIT_RE.search(clause))


def _pp_recovery_limited(sentence):
    """True when a cap word limits, or may limit, the recovered amount."""
    return any(
        _PP_LIMIT_RE.search(clause)
        and (
            index == 0
            or not _pp_caps_only_metrics(clause)
            or _PP_LIMIT_ON_RECOVERY_RE.search(clause)
        )
        for index, clause in enumerate(_pp_clauses(sentence))
    )


def _pp_commitment_clean(sentence):
    """True when a protection sentence is neither excluded nor limited."""
    match_text = _normalize_apostrophes(sentence)
    return not _pp_recovery_limited(sentence) and not any(
        pattern.search(match_text) for pattern in _PP_COMMITMENT_EXCLUSIONS
    )


# --- Affirmative eligibility (positive proof of a commitment) -----------------
#
# A pricing, tariff or payment sentence reads "Customer commitment" only when this
# section can parse it into a binding duty, an eligible scope and a recovery that is
# not partial, and nothing else in the supplied text competes with it. The grammar
# is closed: a word it does not know leaves the sentence at Needs review. The phrase
# screens above can still veto a commitment; they can no longer create one.

_PP_ELIGIBILITY_RULE = 'cra04-eligibility-1'
# "Material cost increases shall be passed through to Customer" names the whole class
# without "all" or "100%". The playbook asks are written the same way, so it counts,
# and the panel says the extent is unstated. False requires an express extent.
_PP_ACCEPT_UNSTATED_EXTENT = True

_PP_REASONS = {
    'NO_BINDING_DUTY': 'no binding customer duty to pay the full cost was found',
    'WRONG_DIRECTION': 'the payment runs from Manufacturer, not from Customer',
    'SCOPE_UNKNOWN': 'the costs covered are not clear',
    'SAVINGS_ONLY': 'only savings are covered, not increases',
    'EXTENT_UNKNOWN': 'full recovery of actual cost is not stated',
    'EXTENT_PARTIAL': 'recovery is partial, shared, capped or controlled by Customer',
    'CONTINGENT': 'payment or recovery depends on a condition',
    'COMPETING_ALLOCATION': 'Manufacturer also carries a cost in the same scope',
    'UNRESOLVED_OVERLAP': 'another term touches the same costs and its effect is not clear',
    'UNRESOLVED_REFERENCE': 'the term depends on a section or schedule that was not resolved',
    'UNRESOLVED_PRECEDENCE': 'another term may override this one',
    'PARSE_INCOMPLETE': 'part of the wording could not be read with certainty',
    'SCOPE_INCOMPLETE': 'component and material costs are not covered',
}
_PP_ALL_COSTS = ('component', 'material', 'labor', 'freight')
_PP_CATEGORY = {
    'component': 'component', 'components': 'component', 'material': 'material',
    'materials': 'material', 'labor': 'labor', 'labour': 'labor', 'freight': 'freight',
    'shipping': 'freight',
}
_PP_TARIFF_WORDS = frozenset(
    'tariff tariffs duty duties customs tax taxes import trade remedy remedies'.split())
_PP_OTHER_SCOPE_WORDS = frozenset('storage warehouse warehousing inventory tooling'.split())
_PP_COST_NOUNS = frozenset('cost costs charge charges expense expenses fee fees'.split())
_PP_PRICE_NOUNS = frozenset('price prices pricing'.split())
_PP_CHANGE_WORDS = frozenset(
    'increase increases change changes increased additional incremental higher surcharge '
    'surcharges ppv'.split())
_PP_SAVING_WORDS = frozenset(
    'saving savings decrease decreases reduction reductions rebate rebates credit credits '
    'discount discounts refund refunds'.split())
_PP_WHOLE_WORDS = frozenset('all any each every 100% both'.split())
_PP_PLAIN_WORDS = frozenset(
    'the a an of in to for on and or as well together along with plus actual actually '
    'documented incurred such those these same its applicable raw upward downward '
    'manufacturer\'s'.split())
_PP_OBJECT_WORDS = (
    frozenset(_PP_CATEGORY) | _PP_TARIFF_WORDS | _PP_OTHER_SCOPE_WORDS | _PP_COST_NOUNS
    | _PP_PRICE_NOUNS | _PP_CHANGE_WORDS | _PP_SAVING_WORDS | _PP_WHOLE_WORDS | _PP_PLAIN_WORDS
)
_PP_WHOLE = r'(?:100(?:\.0+)?\s*(?:%|per\s?cent)|(?:one\s+)?hundred\s+per\s?cent(?:\s*\(100\s*%\))?)'
# Wording that states the whole cost is recovered.
_PP_FULL_TAIL_RE = re.compile(
    rf'\bat\s+(?:a\s+rate\s+(?:of|equal\s+to)\s+)?{_PP_WHOLE}'
    r'(?:\s+of\s+(?:the\s+)?(?:actual\s+)?increases?)?|'
    rf'\bon\s+an?\s+(?:{_PP_WHOLE}|1\s*:\s*1|one-to-one|dollar[\s-]for[\s-]dollar)\s+basis|'
    r'\bdollar[\s-]for[\s-]dollar\b|\bin\s+full\b|\bat\s+(?:actual\s+)?cost\b',
)
# Wording that adds timing, mechanics or an exact covered period, and no limit.
_PP_NEUTRAL_TAIL_RE = re.compile(
    r',?\s*\b(?:'
    r'(?:up)?on\s+(?:prior\s+)?(?:written\s+)?notice|after\s+(?:prior\s+)?(?:written\s+)?notice|'
    r'within\s+(?:[a-z-]+\s+)?\(?\d+\)?\s+(?:business\s+|calendar\s+)?days'
    r'(?:\s+(?:of|after|from)\s+(?:receipt\s+of\s+)?(?:the\s+|an?\s+)?(?:written\s+)?'
    r'(?:invoice(?:\s+date)?|notice|receipt))?|'
    r'effective\s+the\s+first\s+day\s+of\s+each\s+(?:month|quarter|year)|'
    r'(?:each|every)\s+(?:month|quarter|year)|at\s+any\s+time|when\s+(?:assessed|invoiced|incurred)|'
    r'(?:during|over)\s+the\s+(?:first\s+\w+\s+(?:months?|years?)(?:\s+of\s+the\s+term)?|term)|'
    r'on\s+or\s+after\s+\d{1,2}/\d{1,2}/\d{4}|(?:imposed\s+)?after\s+the\s+quote(?:\s+date)?|'
    r'above\s+the\s+quoted\s+(?:cost|price)|'
    r'(?:(?:that|which)\s+(?:is|are)\s+)?(?:incurred|paid|borne|passed\s+through)\s+by\s+'
    r'manufacturer(?:\s+or\s+its\s+suppliers)?|'
    r'(?:that|which)\s+manufacturer\s+(?:may\s+|actually\s+)?incurs?|passed\s+through\s+to\s+customer|'
    r'quoted\s+by\s+a\s+third\s+party\s+manufacturer|'
    r'(?:or\s+at\s+manufacturer\'s\s+election\s+to|or)\s+its\s+designee|'
    r'at\s+manufacturer\'s\s+election|for\s+part\s+numbers\s+in\s+schedule\s+\w+|'
    r'notified\s+by\s+\d{1,2}:\d{2}\s+on\s+any\s+business\s+day|for\s+\d+:\d+\s+solder|'
    r'on\s+a\s+\d+-\d+\s+day\s+cycle'
    r')(?![\w%]),?',
)
_PP_CAUSE_RE = re.compile(
    r'\bresulting\s+from\s+((?:(?:raw|and|component|material|labou?r|freight)\s+)+)'
    r'costs?\s+(?:changes?|increases?)\b',
)
_PP_REFERENCE_RE = re.compile(r'\b(?:section|schedule|exhibit|annex|appendix|article)\b')
_PP_DUTY = r'(?:shall|will|must)'
_PP_CUSTOMER_PAYS_RE = re.compile(
    rf'^customer\s+{_PP_DUTY}\s+(?:promptly\s+|fully\s+)?(?:bear|pay|reimburse)\b\s*'
    r'(?:manufacturer\b)?(?P<object>.*)$',
)
_PP_PASSED_RES = (
    re.compile(
        r'^manufacturer\s+(?:shall|will|must|may)\s+pass\s+through\s+(?P<full>in\s+full\s+)?'
        r'to\s+customer\s+(?P<object>.+)$',
    ),
    re.compile(
        r'^manufacturer\s+(?:shall|will|must|may)\s+pass\s+through\s+(?P<object>.+?)\s+'
        r'(?P<full>in\s+full\s+)?to\s+customer\b(?P<tail>.*)$',
    ),
    re.compile(
        rf'^(?P<object>.+?)\s+(?:(?:{_PP_DUTY}\s+be|is|are)\s+(?:fully\s+)?passed|pass|passes)\s+'
        r'through\s+(?P<full>in\s+full\s+)?to\s+customer\b(?P<tail>.*)$',
    ),
    re.compile(
        rf'^(?P<object>.+?)\s+{_PP_DUTY}\s+be\s+(?:fully\s+)?(?:borne|paid|reimbursed)\s+'
        r'(?P<full>in\s+full\s+)?by\s+customer\b(?P<tail>.*)$',
    ),
)
_PP_MAY_ADJUST_RE = re.compile(r'^manufacturer\s+may\s+(?:adjust|increase)\s+(?P<object>.+)$')
_PP_PURPOSE_RE = re.compile(r'\b(?:to\s+(?:recover|reflect|pass\s+(?:through|on))|for)\b')
_PP_INDEXED_PRICE_RE = re.compile(
    rf'^(?P<price>(?:[\w,]+\s+)*prices?)\s+{_PP_DUTY}\s+be\s+adjusted\s+(?P<how>.*?)\bfor\s+'
    r'(?P<object>.+)$',
)

# Another clause overlaps the topic when it names a covered cost, or costs generally.
_PP_SCOPE_NOUN = (
    r'(?:costs?|charges?|expenses?|fees?|surcharges?|invoices?|bills?|carriers?|purchases?|'
    r'prices?|pricing|increases?|recovery|reimbursement|pass[\s-]through)'
)
_PP_OTHER_COST_RE = re.compile(
    r'\b(?:storage|warehous(?:e|ing)|inventory|tooling)(?:\s+and\s+(?:storage|warehous(?:e|ing)|'
    r'inventory|tooling))*\s+(?:costs?|charges?|expenses?|fees?)\b(?:\s+(?:for|of|on)\s+'
    r'(?:(?!\band\b|\bor\b|\bplus\b)[^,;])+)?|'
    r'\b(?:costs?|charges?|expenses?|fees?)\s+(?:of|for)\s+(?:storage|warehous(?:e|ing)|inventory|'
    r'tooling)\b|\blabor\s+union\s+dues\b',
)
_PP_SAVING_PHRASE_RE = re.compile(
    r'\b(?:(?:component|material|labou?r|freight|raw|costs?|prices?|tariffs?|duty)\s+)*'
    r'(?:savings?|rebates?|refunds?)\b',
)
_PP_COST_OVERLAP_RE = re.compile(
    r'\b(?:component|components|materials?|labou?r|freight|shipping|transport(?:ation)?|'
    r'logistics|production|manufacturing|assembly|conversion|procurement)\b'
    rf'(?:\s*,?\s*(?:and\s+|or\s+)?[\w-]+){{0,3}}?\s+{_PP_SCOPE_NOUN}\b|'
    r'\btransport(?:ation)?\s+is\b|'
    r'\b(?:labou?r|freight|shipping)\b(?!\s+(?:union|hours?|carriers?|law|laws|terms?|forwarders?|'
    r'schedule|instructions?|address|documents?|dates?|marks?)\b)|'
    r'\b(?:costs?|charges?|expenses?)\s+(?:of|for)\s+(?:the\s+|all\s+|any\s+)?'
    r'(?:components?|(?:raw\s+)?materials?|labou?r|freight|shipping|production)\b|'
    r'\b(?:all|any|the|such|those|these|other|its|remaining|actual|related|associated|additional)\s+'
    r'(?:costs?|expenses?)\b(?!\s+of\s+(?:storage|tooling|inventory))|^costs?\b|'
    r'\b(?:costs?|expenses?)\s+of\s+(?:any|every|whatever)\b|'
    r'\b(?:cost|price)\s+(?:increases?|changes?)\b|\b(?:all|any|such|the|those|these)\s+increases?\b',
)
_PP_TARIFF_OVERLAP_RE = re.compile(
    r'\b(?:tariffs?|duties|customs|import\s+(?:tax(?:es)?|costs?|charges?)|trade\s+remed(?:y|ies))\b|'
    r'\b(?:all|any|such|those|these|other)\s+(?:costs?|charges?|expenses?|taxes|increases?)\b'
    r'(?!\s+of\s+(?:storage|tooling|inventory))',
)
_PP_PRONOUN_RE = re.compile(
    r'\b(?:it|them|this|these|those|such|remainder|balance|rest|difference|shortfall)\b',
)
_PP_FINITE_RE = re.compile(
    r'\b(?:shall|will|must|may|can|is|are|has|have|had|pays?|bears?|absorbs?|applies|apply|'
    r'includ\w+|exclud\w+|requires?|needs?|sits?|stays?|remains?|rests?|falls?|covers?|assumes?|'
    r'retains?|waives?|agrees?|accepts?|guarantees?)\b',
)
_PP_ACTOR = r'(?:manufacturer|customer|the\s+parties|(?:either|each)\s+party)'
# Duties that do not decide who carries a cost.
_PP_NEUTRAL_DUTY_RE = re.compile(
    rf'^{_PP_ACTOR}\s+(?:shall|will|must|may)\s+(?:\w+ly\s+)?(?:'
    r'notify|document|report|file|calculate|track|review|monitor|estimate|quote|itemi[sz]e|'
    r'substantiate|minimi[sz]e|mitigate|perform|adjust|'
    r'(?:provide|furnish|supply)\s+(?:(?:all|any|the|necessary|required)\s+)*labou?r\b(?!\s+'
    r'(?:and\s+\w+\s+)?(?:costs?|charges?|expenses?|fees?))|'
    r'(?:invoice|bill|charge)\s+customer|recover\b(?=.*\bfrom\s+customer\b)|'
    r'(?:give|provide|submit|deliver|send|keep|maintain|retain)\s+(?:\w+\s+){0,4}?'
    r'(?:notices?|evidence|documentation|reports?|records?|details?|estimates?))\b'
    r'(?P<rest>.*)$',
)
_PP_NOT_CARRIED_RE = re.compile(
    r'^manufacturer\s+(?:shall|will|must|is)\s+not\s+(?:be\s+)?'
    r'(?:bear|pay|absorb|incur|fund|liable\s+for|responsible\s+for|required\s+to\s+(?:bear|pay))\b',
)
_PP_BURDEN_RE = re.compile(
    r'\bmanufacturer\s+(?:shall|will|must|may|is|agrees|pays|bears|absorbs|funds|covers)\b|'
    r'\bby\s+manufacturer\b|\bmanufacturer\'s\s+(?:\w+\s+)?(?:cost|expense|account|responsibility)\b|'
    r'\b(?:with|of)\s+manufacturer\b',
)
# "Bear", "absorb" and "credit" say who ends up with the cost, so a separate
# reimbursement contradicts them. Other payments can be an advance.
_PP_FINAL_BURDEN_RE = re.compile(r'\b(?:bears?|borne|absorb\w*|credit\w*)\b')
_PP_REPAID_RE = re.compile(
    r'\b(?:costs?|charges?|expenses?|freight|labou?r|manufacturer)\s+(?:and\s+)?'
    r'(?:(?:that|which|is|are|shall|be|to)\s+)*(?:reimbursed\s+(?:in\s+full\s+)?by\s+customer|'
    r'at\s+customer\'s\s+(?:sole\s+)?(?:cost|expense)|for\s+customer\'s\s+account)$|'
    r'\band\s+(?:shall\s+|may\s+)?(?:invoice|bill|charge)\s+customer\s+for\s+'
    r'(?:such|those|these|the\s+same)(?:\s+(?:costs?|charges?|expenses?))?$',
)
_PP_LINKED_REPAYMENT_RE = re.compile(
    rf'^customer\s+{_PP_DUTY}\s+(?:promptly\s+|fully\s+)?reimburse\b(?:\s+manufacturer\b)?'
    r'(?P<object>.*)$|'
    rf'^(?P<subject>(?:such|those|these)\b.*?)\s+{_PP_DUTY}\s+be\s+reimbursed\s+(?:in\s+full\s+)?'
    r'by\s+customer\b.*$',
)
_PP_DEFINITION_RE = re.compile(
    r'\bcosts?\b[^.;]{0,40}?\b(?:means?|refers?\s+to|(?:is|are)\s+defined|includes?\s+only|excludes?)\b')
_PP_OVERRIDE_RE = re.compile(
    r'\b(?:amend(?:s|ed|ment)?|supersed\w+|notwithstanding|in\s+lieu\s+of|prevails?)\b')
_PP_QUALIFIER_START_RE = re.compile(
    r'^(?:except|unless|subject\s+to|provided|to\s+the\s+extent|save|other\s+than)\b')

# A later sentence that limits the recovery without naming the cost again.
_PP_RECOVERY_REFERENCE_RE = re.compile(
    r'\breimburs\w*|\bcost\s+recovery\b|\bpass(?:ed)?\s+through\b|\b(?:the\s+)?foregoing\b|'
    r'\b(?:this|such|that)\s+(?:obligation|adjustment|amount|recovery|right|section|clause)\b|'
    r'\bcustomer\'s\s+(?:obligations?|liability|share|contribution)\b')
_PP_RESTRICTS_RE = re.compile(
    r'\b(?:limited|cap(?:s|ped)?|maximum|exceed\w*|not|no|only|unless|if|except|excluding|subject|until|'
    r'reject\w*|refuse|decline|approv\w+|consent|discretion|reduce[ds]?|waive[ds]?|expires?|ends?)\b')
# "Manufacturer shall reimburse Customer for the same."
_PP_PAID_BACK_RE = re.compile(
    r'^manufacturer\s+(?:shall|will|must)\s+(?:reimburse|refund|repay|credit)\b.*'
    r'\b(?:such|those|these|same|them|it)\b')
# "Such duty lapses after one year", straight after the promise it refers to.
_PP_REFERS_BACK_RE = re.compile(
    r'^(?:such|this|that|these|those|it|the\s+(?:foregoing|above|same))\b(?!\s+agreement\b)')
# "at its cost" on a repair or similar duty, unless the duty moves or makes goods.
_PP_OWN_COST_RE = re.compile(r'\bat\s+its\s+(?:own\s+|sole\s+)?(?:costs?|expense)\b')
_PP_MOVES_GOODS_RE = re.compile(
    r'\b(?:ship\w*|deliver\w*|transport\w*|freight|labou?r|materials?|components?)\b')

# Context is read the same way as the recovery itself: a sentence about money must be
# recognized as harmless. One that is not recognized withholds the commitment.
_PP_ECONOMIC_RE = re.compile(
    r'\b(?:pay|pays|paid|payable|payments?|pric(?:e|es|ed|ing)|costs?|expenses?|charges?|charged|fees?|'
    r'surcharges?|fund\w*|financ(?:e|es|ed|ing)|reimburs\w*|increases?|lev(?:y|ies)|wages?|overtime|'
    r'salar\w+|spend\w*|budget\w*|underwrit\w*|recourse|volatility|inflation|payroll|overruns?|'
    r'bills?\s+of\s+materials?|carrier\s+invoices?|manufacturer\'s\s+(?:sole\s+|own\s+)?risk)\b|'
    r'\b(?:section|clause|paragraph)\s+[\d.]+\s+(?:\w+\s+){0,2}?(?:not|only|deleted|waived|void)\b')
_PP_MONEY_ITEM_RE = re.compile(
    r'\b(?:pric(?:e|es|ing)|costs?|expenses?|charges|fees?|surcharges?|increases?|lev(?:y|ies)|wages?|'
    r'overtime|salar\w+|payroll|budget\w*|overruns?|invoices?|bills?)\b')
_PP_INVOICE_DUTY_RE = re.compile(
    rf'^customer\s+{_PP_DUTY}\s+(?:\w+ly\s+)?(?:pay|remit|settle)\s+(?:\w+\s+){{0,3}}?invoices?\b')
# Subjects outside component, material, labor, freight and tariff recovery.
_PP_UNRELATED_SUBJECT_RE = re.compile(
    r'\b(?:its|their)\s+own\s+(?:\w+\s+)?(?:costs?|expenses?|fees?|taxes|income)\b|'
    r'\b(?:attorneys?\'?|legal|court|litigation|arbitration|audit|travel|insurance|insure\w*|premiums?|'
    r'indemn\w+|damages|warrant(?:y|ies)|defective|nonconforming|returned|recalls?|rework|repairs?|'
    r'terminat\w+|cancell?ation|confidential\w*|interest|income|royalt(?:y|ies)|licen[sc]es?|'
    r'engineering|nre|labor\s+union\s+dues|resale|retail|qualification|certification|free\s+of\s+charge)\b'
    r'\'?(?:\s+(?:costs?|expenses?|charges?|fees?|pric(?:es?|ing)|taxes)(?:\s+and\s+(?:costs|expenses|fees)\b)?)?')
_PP_PRICE_POINTER_RE = re.compile(
    r'^(?:the\s+)?(?:\w+\s+){0,2}pric(?:es?|ing)\s+(?:for\s+(?:the\s+)?products\s+)?(?:is|are|shall\s+be)\s+'
    r'(?:set\s+(?:out|forth)|listed|stated|shown|specified|quoted)\s+in\s+(?:us\s+dollars|usd|'
    r'(?:the\s+)?(?:applicable\s+)?(?:schedule|exhibit|statement|quote|quotation|purchase)\b[\w\s]*)$')
_PP_PAYMENT_MECHANICS_RE = re.compile(
    r'^(?:(?:all\s+|late\s+|undisputed\s+)?(?:payments?|invoices?|amounts?)|payment\s+terms|'
    r'manufacturer\s+(?:shall|will|may)\s+(?:issue|submit|send)\s+(?:\w+\s+){0,2}invoices?|'
    r'manufacturer\s+may\s+suspend)\b')
_PP_CUSTOMER_OWES_RE = re.compile(
    rf'^customer\s+(?:{_PP_DUTY}\s+(?:promptly\s+)?(?:pay|bear|reimburse|remit)|pays)\b')

# Payment: a second payer, or an event other than an invoice, delivery or date.
_PP_DOWNSTREAM_RE = re.compile(
    r'\bend[\s-](?:customers?|users?|clients?)\b|\b(?:its|customer\'s)\s+(?:own\s+)?'
    r'(?:customers?|clients?|buyers?)\b|\bdownstream\b|\bpay[\s-](?:if|when)[\s-]paid\b|'
    r'\b(?:contingent|conditional|conditioned|dependent)\s+(?:up)?on\b',
)
_PP_PAYMENT_CONDITION_RE = re.compile(
    r'\b(?:receipt\s+of|receiv\w+)\s+(?:\w+(?:\'s)?\s+){0,3}?(?:payments?|funds?|proceeds)\b|'
    r'\bpaid\s+by\b|\b(?:provided|once|until|unless|if(?!\s+any$)|to\s+the\s+extent|as\s+and\s+when|'
    r'so\s+long\s+as|acceptance|approv\w+|satisf\w+|discretion\w*)\b',
)
_PP_SUPPLIER_PAYER_RE = re.compile(
    r'\bmanufacturer\s+(?:shall|will|must|may|agrees\s+to)\s+(?:\w+ly\s+)?(?:pay|remit|make)\b|'
    r'\b(?:paid|payable|due|made)\s+by\s+manufacturer\b',
)
_PP_PAYMENT_WORDS = frozenset(
    'customer manufacturer manufacturer\'s customer\'s shall will must has have agrees to pay pays '
    'paid payable payment payments be is are made make due falls remit settle invoice invoices '
    'invoiced undisputed disputed dispute correct valid proper each all any every the a an of on '
    'from after following in at and or not whether by under its this agreement receipt date dates '
    'net terms term period days day calendar business within upon shipment delivery advance full '
    'promptly amounts amount sums sum fees balance charges products goods state interest late '
    'accrues accrue applies apply overdue balances require requires for new programs rate per month annum year review material cost savings passed through wire '
    'transfer electronic one two ten fifteen twenty thirty forty five forty-five'.split())


def _pp_plain(text):
    """Lower-case ``text`` with one name for each party and no end punctuation."""
    text = _normalize_ws(_normalize_apostrophes(text)).lower()
    text = re.sub(r'\b(?:the\s+)?(?:customer|buyer|purchaser)\b', 'customer', text)
    text = re.sub(r'\b(?:the\s+)?(?:manufacturer|supplier|seller|contractor)\b', 'manufacturer', text)
    text = re.sub(r'\bpass(ed)?-through\b', r'pass\1 through', text)
    text = re.sub(_PP_WHOLE, '100%', text)
    return re.sub(r'^customer\s+agrees\s+that\s+', '', text.strip(' .,;:'))


def _pp_statements(sentence):
    """Statements in ``sentence``, each with the index of its CRA-04 clause.

    Goes one step past ``_pp_clauses``: "X shall be passed through and Y shall be
    paid" is two statements. A joined list or a relative clause stays whole.
    """
    out = []
    for index, clause in enumerate(_pp_clauses(sentence)):
        text = _pp_plain(clause)
        start = 0
        for match in re.finditer(r'\s+(?:and|but)\s+', text):
            left, right = text[start:match.start()], text[match.end():]
            subject = re.match(
                r'(?:(?!\b(?:and|but|that|which)\b)[^,;])+?\s(?:shall|will|must|may|is|are)\b', right)
            if subject and re.search(r'\b(?:shall|will|must|may|is|are)\b', left):
                out.append((index, left.strip(' ,')))
                start = match.end()
        if text[start:]:
            out.append((index, text[start:]))
    return out


def _pp_read_object(text, topic_id, full=False):
    """Read what is recovered as ``(evidence, '')``, or ``(None, reason)``.

    Every word must belong to the closed vocabulary once known mechanics are taken
    out, so an unfamiliar qualifier is never dropped silently.
    """
    text = ' ' + text.strip()
    savings = any(word in _PP_SAVING_WORDS for word in re.findall(r'[a-z]+', text))
    if not savings:
        text = _PP_CAUSE_RE.sub(r'\1', text)
    text = re.sub(r'\ball\s+amounts\s+manufacturer\s+pays\s+for\b', 'all actual costs', text)
    text = re.sub(
        r'(?:\$[\d,.]+\s+per\s+unit|\b\d[\d,]*\s+pounds\s+of\s+raw\s+materials?)\s+and\s+(?=all\b)',
        '', text)
    text = re.sub(r'\bthe\s+(?:full|entire|total)\s+amount\s+of\b', '100%', text)
    text, count = _PP_FULL_TAIL_RE.subn(' ', text)
    full = full or bool(count)
    text = _PP_NEUTRAL_TAIL_RE.sub(' ', text)
    words = re.findall(r'[^\s,]+', text)
    unknown = [word for word in words if word not in _PP_OBJECT_WORDS]
    if unknown:
        if _PP_REFERENCE_RE.search(text):
            return None, 'UNRESOLVED_REFERENCE'
        if _PP_SHARE_RE.search(text) or _PP_PARTIAL_RECOVERY_RE.search(text) or 'up' in unknown:
            return None, 'EXTENT_PARTIAL'
        return None, 'PARSE_INCOMPLETE'

    whole = full or any(word in _PP_WHOLE_WORDS for word in words)
    stated = full or '100%' in words or bool({'actual', 'documented', 'incurred'} & set(words))
    items = [set(re.findall(r'[^\s,]+', item)) for item in _PP_ITEM_SPLIT_RE.split(text)]
    owed = [item for item in items if item and not item & _PP_SAVING_WORDS]
    subject = set().union(*owed) if owed else set()
    if savings and not subject & _PP_CHANGE_WORDS:
        return None, 'SAVINGS_ONLY'
    changes = bool(subject & _PP_CHANGE_WORDS)
    if topic_id == 'tariffs_duties':
        if not any(item & _PP_TARIFF_WORDS for item in owed):
            return None, 'SCOPE_UNKNOWN'
        scope = ['tariff']
    else:
        named = [item for item in owed if not item & (_PP_TARIFF_WORDS | _PP_OTHER_SCOPE_WORDS)]
        if changes:
            # "material cost increases and freight costs": the second is a whole
            # cost, not an increase, and is covered only when its extent is stated.
            named = [
                item for item in named
                if item & _PP_CHANGE_WORDS or not item & (_PP_COST_NOUNS | _PP_PRICE_NOUNS)
                or full or item & _PP_WHOLE_WORDS
            ]
            if not any(item & _PP_CHANGE_WORDS for item in named):
                return None, 'SCOPE_UNKNOWN'
        elif not subject & _PP_COST_NOUNS:
            return None, 'SCOPE_UNKNOWN'
        elif not (whole and stated):
            return None, 'EXTENT_UNKNOWN'
        found = {_PP_CATEGORY[word] for item in named for word in item if word in _PP_CATEGORY}
        if not found and len(named) < len([item for item in items if item]):
            # "increases and decreases in material costs"
            found = {
                _PP_CATEGORY[word] for item in items for word in item
                if word in _PP_CATEGORY and not item & (_PP_TARIFF_WORDS | _PP_OTHER_SCOPE_WORDS)
            }
        if not found:
            if not subject & (_PP_COST_NOUNS | _PP_PRICE_NOUNS) or subject & (
                _PP_TARIFF_WORDS | _PP_OTHER_SCOPE_WORDS
            ):
                return None, 'SCOPE_UNKNOWN'
            found = set(_PP_ALL_COSTS)
        scope = [name for name in _PP_ALL_COSTS if name in found]
    if not whole and not _PP_ACCEPT_UNSTATED_EXTENT:
        return None, 'EXTENT_UNKNOWN'
    return {
        'scope': scope,
        'basis': 'increases' if changes else 'actual costs',
        'extent': 'full' if whole else 'unstated',
    }, ''


def _pp_read_price_right(text, topic_id):
    """Read "Manufacturer may adjust <prices> [to recover <costs>]"."""
    if topic_id != 'component_cost_change':
        return None, 'NO_BINDING_DUTY'
    text = _PP_NEUTRAL_TAIL_RE.sub(' ', ' ' + text)
    price, *purposes = _PP_PURPOSE_RE.split(text)
    words = re.findall(r'[^\s,]+', price)
    if any(word not in _PP_OBJECT_WORDS for word in words):
        partial = _PP_SHARE_RE.search(price) or _PP_PARTIAL_RECOVERY_RE.search(price)
        return None, 'EXTENT_PARTIAL' if partial else 'PARSE_INCOMPLETE'
    if not set(words) & (_PP_PRICE_NOUNS | _PP_COST_NOUNS):
        return None, 'SCOPE_UNKNOWN'
    found = {_PP_CATEGORY[word] for word in words if word in _PP_CATEGORY}
    evidence = {
        'scope': [name for name in _PP_ALL_COSTS if name in found] or list(_PP_ALL_COSTS),
        'basis': 'increases', 'extent': 'unstated',
    }
    read = []
    for purpose in purposes:
        if _PP_SAVINGS_RE.search(purpose) and not _PP_INCREASE_RE.search(purpose):
            continue
        result, reason = _pp_read_object(re.sub(r'\s+and\s*$', '', purpose), topic_id)
        if result is None:
            return None, reason
        read.append(result)
    if purposes and not read:
        return None, 'SAVINGS_ONLY'
    if read:
        covered = {name for result in read for name in result['scope']}
        evidence['scope'] = [name for name in _PP_ALL_COSTS if name in covered]
        if all(result['extent'] == 'full' for result in read):
            evidence['extent'] = 'full'
    if evidence['extent'] != 'full' and not _PP_ACCEPT_UNSTATED_EXTENT:
        return None, 'EXTENT_UNKNOWN'
    return evidence, ''


def _pp_read_recovery(statement, topic_id):
    """Positive proof that ``statement`` gives Manufacturer full recovery.

    Returns ``(evidence, '')`` or ``(None, reason)``. ``NO_BINDING_DUTY`` means the
    statement is not one of the recognized recovery constructions at all.
    """
    match = _PP_CUSTOMER_PAYS_RE.match(statement)
    if match:
        return _pp_read_object(match.group('object'), topic_id)
    for pattern in _PP_PASSED_RES:
        match = pattern.match(statement)
        if match:
            parts = match.groupdict()
            return _pp_read_object(
                f"{parts['object']} {parts.get('tail') or ''}", topic_id, bool(parts.get('full')))
    match = _PP_INDEXED_PRICE_RE.match(statement)
    if match:
        how = match.group('how')
        extra = re.sub(r'dollar[\s-]for[\s-]dollar|upwards?|downwards?|and|or|up|down|[\s,]', '', how)
        if extra or not re.search(r'dollar[\s-]for[\s-]dollar', how):
            return None, 'EXTENT_UNKNOWN'
        if not re.search(r'\bup', how) and not re.search(r'\bincreases?\b', match.group('object')):
            return None, 'SAVINGS_ONLY'
        return _pp_read_object(match.group('object'), topic_id, True)
    match = _PP_MAY_ADJUST_RE.match(statement)
    if match:
        return _pp_read_price_right(match.group('object'), topic_id)
    return None, 'NO_BINDING_DUTY'


def _pp_scope_overlap(statement, topic_id):
    """True when ``statement`` names a cost the topic covers, or costs generally."""
    text = _PP_SAVING_PHRASE_RE.sub(' ', _PP_OTHER_COST_RE.sub(' ', statement))
    if not _PP_MOVES_GOODS_RE.search(text):
        text = _PP_OWN_COST_RE.sub(' ', text)
    elif topic_id == 'component_cost_change' and _PP_OWN_COST_RE.search(text):
        return True
    pattern = _PP_TARIFF_OVERLAP_RE if topic_id == 'tariffs_duties' else _PP_COST_OVERLAP_RE
    return bool(pattern.search(text.strip()))


def _pp_repaid(statement, following):
    """True when Customer expressly repays the cost Manufacturer advances here.

    The repayment must point back at that cost ("those same freight costs"). A
    separate promise to pay freight is a competing allocation, not a bridge.
    """
    if _PP_FINAL_BURDEN_RE.search(statement):
        return False
    if _PP_REPAID_RE.search(statement):
        return True
    paid = {_PP_CATEGORY[word] for word in re.findall(r'[a-z]+', statement) if word in _PP_CATEGORY}
    for other in following:
        match = _PP_LINKED_REPAYMENT_RE.match(other)
        if not match:
            continue
        repaid = match.group('object')
        if repaid is None:
            repaid = match.group('subject')
        text = _PP_NEUTRAL_TAIL_RE.sub(' ', _PP_FULL_TAIL_RE.sub(' ', ' ' + repaid)).strip()
        words = re.findall(r'[^\s,]+', text)
        if any(word not in _PP_OBJECT_WORDS for word in words):
            continue
        named = {_PP_CATEGORY[word] for word in words if word in _PP_CATEGORY}
        if set(words) & (_PP_CHANGE_WORDS | _PP_SAVING_WORDS | _PP_OTHER_SCOPE_WORDS):
            continue
        if (not words or set(words) & {'such', 'those', 'these', 'same'}) and (
            not named or paid <= named
        ):
            return True
    return False


def _pp_money_term_is_harmless(statement, topic_id):
    """True when a statement that names no covered cost cannot affect the recovery.

    A statement about money is harmless only when its subject is recognized as
    separate. Anything else about money may touch the recovery.
    """
    text = _PP_SAVING_PHRASE_RE.sub(' ', _PP_OTHER_COST_RE.sub(' ', statement))
    if not _PP_ECONOMIC_RE.search(text):
        return True
    if _PP_INVOICE_DUTY_RE.match(text):
        # When an invoice is paid does not say which costs it may include.
        return not re.search(r'\b(?:pric\w+|costs?|increases?|surcharges?|only)\b', text)
    restricted = _PP_RESTRICTS_RE.search(text)
    if _PP_CUSTOMER_OWES_RE.match(text):
        return not restricted
    if _PP_NOT_CARRIED_RE.match(statement):
        return True
    unrelated = _PP_UNRELATED_SUBJECT_RE.sub(' ', statement)
    if unrelated != statement and not _PP_MONEY_ITEM_RE.search(
        re.sub(r'\bat\s+(?:manufacturer\'s|customer\'s|its)\s+(?:own\s+|sole\s+)?(?:cost|expense)\b',
               ' ', _PP_OTHER_COST_RE.sub(' ', unrelated))
    ):
        return True
    if _PP_PRICE_POINTER_RE.match(statement) or _PP_PAYMENT_MECHANICS_RE.match(statement):
        return True
    neutral = _PP_NEUTRAL_DUTY_RE.match(statement)
    if neutral and not re.search(r'\b(?:and|or|but)\b', neutral.group('rest')):
        return True
    words = set(re.findall(r'[a-z]+', text))
    if topic_id == 'tariffs_duties':
        # Component, material, labor and freight terms are a separate topic.
        return bool(words & set(_PP_CATEGORY)) and not words & _PP_TARIFF_WORDS
    if words & (_PP_TARIFF_WORDS - {'trade', 'import'}):
        return not words & _PP_PRICE_NOUNS
    # Storage, tooling or inventory, with no second money item left beside it.
    separate = _pp_scope_named_other(statement) or _PP_SAVING_PHRASE_RE.search(statement)
    return bool(separate) and not _PP_MONEY_ITEM_RE.search(text)


def _pp_conflict(statement, following, topic_id, same_sentence):
    """Why ``statement`` prevents a commitment made elsewhere, or ``''``.

    Known disjoint or neutral terms are cleared. A term that touches the same costs
    and is not recognized blocks the commitment.
    """
    if topic_id == 'payment_timing':
        if not re.search(r'\b(?:pay|pays|paid|payable|payments?|invoices?)\b', statement):
            return ''
        delivery = re.search(r'\bmanufacturer\s+(?:shall|will|may|must)\b', statement) and not re.search(
            r'\bcustomer\s+(?:shall|will|may|must|pays)\b', statement)
        conditional = not delivery and re.search(
            rf'\bonly\b|\bsubject\s+to\b|\bwhen\b(?!\s+(?:due|invoiced|assessed)\b)|{_PP_PAYMENT_CONDITION_RE.pattern}', statement)
        return 'CONTINGENT' if conditional or _PP_DOWNSTREAM_RE.search(statement) else ''
    if _PP_DEFINITION_RE.search(statement):
        return 'SCOPE_UNKNOWN'
    overlap = _pp_scope_overlap(statement, topic_id)
    if _PP_OVERRIDE_RE.search(statement) and overlap:
        return 'UNRESOLVED_PRECEDENCE'
    if not _PP_FINITE_RE.search(statement):
        if _PP_QUALIFIER_START_RE.match(statement):
            return 'UNRESOLVED_REFERENCE'
        if same_sentence:
            return 'PARSE_INCOMPLETE'
        if len(statement.split()) <= 4 and not re.search(r'\b(?:manufacturer|customer)\b', statement):
            return ''  # a heading or a list label
    evidence, reason = _pp_read_recovery(statement, topic_id)
    if evidence is not None:
        return ''
    if not overlap:
        if _PP_PAID_BACK_RE.match(statement):
            return 'COMPETING_ALLOCATION'
        if same_sentence and _PP_BURDEN_RE.search(statement) and _PP_PRONOUN_RE.search(statement):
            return 'COMPETING_ALLOCATION'
        if (
            _PP_RECOVERY_REFERENCE_RE.search(statement) and _PP_RESTRICTS_RE.search(statement)
            and not _pp_scope_named_other(statement)
        ):
            return 'EXTENT_PARTIAL'
        return '' if _pp_money_term_is_harmless(statement, topic_id) else 'UNRESOLVED_OVERLAP'
    if reason in ('EXTENT_UNKNOWN', 'SCOPE_UNKNOWN', 'SAVINGS_ONLY'):
        return ''
    if _PP_NOT_CARRIED_RE.match(statement):
        return ''
    neutral = _PP_NEUTRAL_DUTY_RE.match(statement)
    if neutral and all(
        word in _PP_OBJECT_WORDS
        for word in re.findall(r'\b(?:and|or|but)\s+([^\s,]+)', neutral.group('rest'))
    ):
        return ''
    if _PP_BURDEN_RE.search(statement):
        return '' if _pp_repaid(statement, following) else 'COMPETING_ALLOCATION'
    if reason != 'NO_BINDING_DUTY':
        return reason
    return 'UNRESOLVED_OVERLAP'


def _pp_only_other_scope_exposed(sentence, topic_id):
    """True when each exposure phrase concerns only storage, tooling or inventory."""
    return all(
        _pp_scope_named_other(statement) and not _pp_scope_overlap(statement, topic_id)
        for _, statement in _pp_statements(sentence)
        if _pp_has_exposure(statement, topic_id)
    ) and not any(
        _phrase_matches_pp(sentence, phrase)
        for phrase in _PP_EXPOSURE_PHRASES[topic_id]
        if 'Manufacturer' not in phrase
    )


def _pp_scope_named_other(statement):
    """True when ``statement`` names storage, tooling or inventory, and no tariff."""
    words = set(re.findall(r'[a-z]+', statement))
    return bool(words & _PP_OTHER_SCOPE_WORDS) and not words & _PP_TARIFF_WORDS


def _pp_prove_recovery(sentence, topic_id):
    """Prove a cost or tariff recovery in ``sentence``: ``(evidence, reason)``."""
    statements = _pp_statements(sentence)
    clauses = _pp_clauses(sentence)
    texts = [text for _, text in statements]
    best = 'NO_BINDING_DUTY'
    proofs = []
    for position, (index, statement) in enumerate(statements):
        evidence, reason = _pp_read_recovery(statement, topic_id)
        if evidence is not None:
            proofs.append((position, index, evidence))
        elif best == 'NO_BINDING_DUTY' and reason != best:
            best = reason
    if not proofs:
        if best == 'NO_BINDING_DUTY' and re.search(
            rf'\bmanufacturer\s+{_PP_DUTY}\s+(?:pay|reimburse|credit)\s+customer\b', ' '.join(texts),
        ):
            best = 'WRONG_DIRECTION'
        return None, best
    proved = {position for position, _, _ in proofs}
    for position, statement in enumerate(texts):
        if position not in proved:
            reason = _pp_conflict(statement, texts[position + 1:], topic_id, True)
            if reason:
                return None, reason
    # The phrase screens stay as vetoes behind the proof.
    if any(_pp_recovery_partial(clauses, index) for _, index, _ in proofs) or (
        _pp_recovery_limited(sentence)
    ):
        return None, 'EXTENT_PARTIAL'
    if not _pp_commitment_clean(sentence):
        return None, 'CONTINGENT'
    if _pp_has_exposure(sentence, topic_id) and not _pp_only_other_scope_exposed(sentence, topic_id):
        return None, 'COMPETING_ALLOCATION'
    covered = {name for _, _, evidence in proofs for name in evidence['scope']}
    bases = {evidence['basis'] for _, _, evidence in proofs}
    return {
        'scope': [name for name in (*_PP_ALL_COSTS, 'tariff') if name in covered],
        'basis': bases.pop() if len(bases) == 1 else 'increases and actual costs',
        'extent': 'full' if all(e['extent'] == 'full' for _, _, e in proofs) else 'unstated',
    }, ''


def _pp_prove_payment(sentence):
    """Prove a Customer payment term in ``sentence``: ``(evidence, reason)``."""
    clauses = _pp_clauses(sentence)
    plain = _pp_plain(sentence)
    banned = not _pp_setoff_carveout(sentence) and any(
        _pp_customer_right_prohibited(clause) for clause in clauses)
    if not banned and not _pp_has_protection(sentence, 'payment_timing'):
        return None, 'NO_BINDING_DUTY'
    if _PP_DOWNSTREAM_RE.search(plain):
        return None, 'CONTINGENT'
    if banned:
        return {'scope': ['no set-off'], 'basis': 'payment', 'extent': 'full'}, ''
    if not _pp_commitment_clean(sentence):
        return None, 'EXTENT_PARTIAL' if _pp_recovery_limited(sentence) else 'CONTINGENT'
    for clause in clauses:
        if not _pp_has_protection(clause, 'payment_timing'):
            continue
        text = _pp_plain(clause)
        if _PP_SUPPLIER_PAYER_RE.search(text):
            return None, 'WRONG_DIRECTION'
        if _PP_PAYMENT_CONDITION_RE.search(text):
            return None, 'CONTINGENT'
        if 'interest' not in text and _PP_SHARE_RE.search(text):
            return None, 'EXTENT_PARTIAL'
        words = re.findall(r"[a-z][a-z'-]*", text)
        if any(word not in _PP_PAYMENT_WORDS for word in words):
            return None, 'PARSE_INCOMPLETE'
    return {'scope': ['payment timing'], 'basis': 'payment', 'extent': 'full'}, ''


def _pp_prove(sentence, topic_id):
    """The one gate every CRA-04 commitment passes: ``(evidence, reason)``."""
    if topic_id == 'payment_timing':
        return _pp_prove_payment(sentence)
    if topic_id in ('component_cost_change', 'tariffs_duties'):
        return _pp_prove_recovery(sentence, topic_id)
    return None, 'SCOPE_UNKNOWN'


def _pp_context_conflicts(units, topic_id):
    """Sentences anywhere in the supplied text that block a commitment, by index."""
    texts = [[text for _, text in _pp_statements(sentence)] for sentence, _ in units]
    found = {}
    for number, statements in enumerate(texts):
        after = texts[number + 1] if number + 1 < len(texts) else []
        for position, statement in enumerate(statements):
            if topic_id != 'payment_timing' and _PP_QUALIFIER_START_RE.match(statement) and (
                not _PP_FINITE_RE.search(statement)
                and (number == 0 or _pp_prove(units[number - 1][0], topic_id)[0] is None)
            ):
                continue  # a stray qualifier that follows some other term
            reason = _pp_conflict(statement, statements[position + 1:] + after, topic_id, False)
            if (
                not reason and number and position == 0 and _PP_REFERS_BACK_RE.match(statement)
                and _pp_read_recovery(statement, topic_id)[1] == 'NO_BINDING_DUTY'
                and _pp_prove(units[number - 1][0], topic_id)[0] is not None
            ):
                reason = 'UNRESOLVED_REFERENCE'
            if reason:
                found[number] = reason
                break
    return found


def _pp_eligibility_note(records):
    """One plain-English line on what is committed, or why it is not."""
    committed = [r for r in records if r['disposition'] == 'commitment' and r['basis'] != 'payment']
    parts = []
    if committed:
        covers = list(dict.fromkeys(
            f"{' and '.join(filter(None, [', '.join(r['scope'][:-1]), r['scope'][-1]]))} "
            f"({r['basis']})" for r in committed))
        parts.append(f"Commitment covers only: {'; '.join(covers)}.")
        if any(r['extent'] == 'unstated' for r in committed):
            parts.append('The wording does not say “all” or “100%”.')
    reasons = list(dict.fromkeys(_PP_REASONS[code] for r in records for code in r['reasons']))
    if reasons:
        parts.append(f"Why review: {'; '.join(reasons)}.")
    return ' '.join(parts)


def _label_pricing_sentence(sentence, topic_id):
    """Assign a sentence label by the CRA-04 priority order for one topic."""
    if _pp_prove(sentence, topic_id)[0] is not None and (
        topic_id != 'payment_timing' or not _pp_has_exposure(sentence, topic_id)
    ):
        return _PP_LABEL_COMMITMENT
    if _pp_has_exposure(sentence, topic_id) and not _pp_has_protection(sentence, topic_id):
        return _PP_LABEL_EXPOSURE
    return _PP_LABEL_NEEDS_REVIEW


def _pricing_topic_status(quotes):
    """Derive topic status from quote labels by the CRA-04 priority order."""
    if not quotes:
        return _PP_STATUS_NOT_FOUND
    labels = {q['label'] for q in quotes}
    has_exposure = _PP_LABEL_EXPOSURE in labels
    has_commit = _PP_LABEL_COMMITMENT in labels
    has_review = _PP_LABEL_NEEDS_REVIEW in labels
    if has_exposure and has_commit:
        return _PP_STATUS_CONFLICTING
    if has_exposure:
        return _PP_STATUS_EXPOSURE
    if has_review:
        return _PP_STATUS_NEEDS_REVIEW
    if labels == {_PP_LABEL_COMMITMENT}:
        return _PP_STATUS_COMMITMENT
    return _PP_STATUS_NEEDS_REVIEW


def build_pricing_payment(state, playbook, clauses):
    """Build the manufacturer pricing/payment screening object, or ``None``.

    Only manufacturing contracts receive a result. A manufacturing contract
    whose loaded playbook lacks ``pricingPayment`` returns an unavailable
    marker. Non-manufacturing (or missing) ``contract_type`` returns ``None``.
    Inventory recovery and demand commitments are checked independently.
    """
    if state.get('contract_type') != 'manufacturing':
        return None

    config = playbook.get('pricingPayment') if isinstance(playbook, dict) else None
    local = state.get('local_llm') if isinstance(state.get('local_llm'), dict) else {}
    truncated = local.get('truncated') is True

    if not isinstance(config, dict) or not isinstance(config.get('topics'), list):
        return {
            'unavailable': True,
            'message': _PP_UNAVAILABLE,
            'truncatedWarning': truncated,
        }

    # Reuse CRA-02/CRA-03 source selection unchanged.
    units, source_label, note = _inventory_recovery_source(state, clauses)
    topics_out = []
    for topic in config['topics']:
        if not isinstance(topic, dict):
            continue
        topic_id = str(topic.get('id') or '')
        matched = []
        seen = set()
        for number, (sentence, section) in enumerate(units):
            quote_text = _normalize_ws(sentence)
            evidence, reason = _pp_prove(quote_text, topic_id)
            # A proved cost recovery is shown even when no playbook term matches it.
            if not _sentence_matches_pp_topic(sentence, topic) and (
                evidence is None or topic_id != 'component_cost_change'
            ):
                continue
            key = (quote_text.lower(), section)
            if key in seen:
                continue
            seen.add(key)
            label = _label_pricing_sentence(quote_text, topic_id)
            matched.append([number, quote_text, section, label, evidence, reason])

        # Context review: a commitment stands only if nothing else in the supplied
        # text competes with it. The competing sentence is quoted beside it.
        conflicts = {}
        if any(row[3] == _PP_LABEL_COMMITMENT for row in matched):
            conflicts = _pp_context_conflicts(units, topic_id)
            # A fixed-price term is its own exposure beside the commitment; only a
            # cost Manufacturer carries takes the commitment away.
            for number, _text, _section, label, _evidence, _reason in matched:
                if label == _PP_LABEL_EXPOSURE and conflicts.get(number) != 'COMPETING_ALLOCATION':
                    conflicts.pop(number, None)
                # A payment sentence already shown for review speaks for itself.
                elif topic_id == 'payment_timing' and label != _PP_LABEL_COMMITMENT:
                    conflicts.pop(number, None)
        shown = {row[0] for row in matched}
        for number, reason in conflicts.items():
            quote_text, section = _normalize_ws(units[number][0]), units[number][1]
            if number not in shown and (quote_text.lower(), section) not in seen:
                seen.add((quote_text.lower(), section))
                matched.append([number, quote_text, section, _PP_LABEL_NEEDS_REVIEW, None, reason])
        matched.sort(key=lambda row: row[0])
        withheld = False
        quotes = []
        records = []
        for _number, quote_text, section, label, evidence, reason in matched:
            reasons = [reason] if reason else []
            if label == _PP_LABEL_COMMITMENT and conflicts:
                label = _PP_LABEL_NEEDS_REVIEW
                reasons = list(dict.fromkeys(conflicts.values()))
                withheld = True
            quote = {'text': quote_text, 'label': label}
            if section:
                quote['section'] = section
            quotes.append(quote)
            if label != _PP_LABEL_EXPOSURE:
                records.append({
                    'text': quote_text,
                    'disposition': (
                        'commitment' if label == _PP_LABEL_COMMITMENT else 'needs review'),
                    **(evidence or {'scope': [], 'basis': '', 'extent': 'unknown'}),
                    'reasons': reasons,
                    'conflictsWith': (
                        [_normalize_ws(units[n][0]) for n in conflicts]
                        if evidence and reasons else []),
                })
        status = _pricing_topic_status(quotes)
        if withheld and any(quote['label'] == _PP_LABEL_EXPOSURE for quote in quotes):
            status = _PP_STATUS_CONFLICTING
        if status == _PP_STATUS_COMMITMENT and topic_id == 'component_cost_change' and not any(
            {'component', 'material'} & set(record['scope']) for record in records
        ):
            # "All freight costs" is a freight commitment, not a component one.
            status = _PP_STATUS_NEEDS_REVIEW
            records[-1]['reasons'] = ['SCOPE_INCOMPLETE']
        entry = {
            'id': topic_id,
            'title': str(topic.get('title') or ''),
            'status': status,
            'quotes': quotes,
            'eligibility': records,
        }
        if status != _PP_STATUS_COMMITMENT:
            entry['proposedAsk'] = str(topic.get('proposedAsk') or '')
        topics_out.append(entry)

    result = {
        'unavailable': False,
        'eligibilityRule': _PP_ELIGIBILITY_RULE,
        'topics': topics_out,
        'truncatedWarning': truncated,
    }
    if source_label:
        result['sourceLabel'] = source_label
    if note:
        result['note'] = note
    return result


def format_pricing_payment_panel(pricing):
    """Return escaped static HTML for the pricing/payment panel, or ``''``.

    Reuses the CRA-03 ``demand-commitments-*`` CSS classes so the template
    ``<style>`` block stays byte-identical to ``d0ba6b3`` while the panel still
    spans the dashboard grid.
    """
    if not pricing:
        return ''

    parts = [
        '<section id="pricingPaymentPanel" class="card demand-commitments-panel" '
        'aria-labelledby="pricingPaymentHeading">',
        f'<h2 class="section-title" id="pricingPaymentHeading">'
        f'{html.escape(_PP_PANEL_TITLE)}</h2>',
    ]

    if pricing.get('truncatedWarning'):
        parts.append(
            f'<p class="demand-commitments-warning">'
            f'{html.escape(_PP_TRUNCATED)}</p>'
        )

    if pricing.get('unavailable'):
        parts.append(
            f'<p class="demand-commitments-note">'
            f'{html.escape(pricing.get("message") or _PP_UNAVAILABLE)}</p>'
        )
    else:
        if pricing.get('sourceLabel'):
            parts.append(
                f'<p class="demand-commitments-source">'
                f'{html.escape(pricing["sourceLabel"])}</p>'
            )
        if pricing.get('note'):
            parts.append(
                f'<p class="demand-commitments-note">'
                f'{html.escape(pricing["note"])}</p>'
            )
        for topic in pricing.get('topics') or []:
            parts.append('<article class="demand-commitments-topic">')
            parts.append(
                f'<h3 class="demand-commitments-topic-title">'
                f'{html.escape(topic.get("title") or "")}</h3>'
            )
            parts.append(
                f'<p class="demand-commitments-status">'
                f'{html.escape(topic.get("status") or "")}</p>'
            )
            for quote in topic.get('quotes') or []:
                parts.append('<blockquote class="demand-commitments-quote">')
                parts.append(
                    f'<p class="demand-commitments-quote-text">'
                    f'{html.escape(quote.get("text") or "")}</p>'
                )
                meta = html.escape(quote.get('label') or '')
                section = quote.get('section') or ''
                if section:
                    meta = f'{meta} · {html.escape(section)}'
                parts.append(
                    f'<p class="demand-commitments-quote-label">{meta}</p>'
                )
                parts.append('</blockquote>')
            eligibility_note = _pp_eligibility_note(topic.get('eligibility') or [])
            if eligibility_note:
                parts.append(
                    f'<p class="demand-commitments-note">'
                    f'{html.escape(eligibility_note)}</p>'
                )
            ask = topic.get('proposedAsk')
            if ask and topic.get('status') != _PP_STATUS_COMMITMENT:
                parts.append(
                    f'<p class="demand-commitments-ask">'
                    f'<span class="demand-commitments-ask-label">'
                    f'{html.escape(_PP_PROPOSED_ASK_LABEL)}</span>: '
                    f'{html.escape(ask)}</p>'
                )
            parts.append('</article>')

    parts.append(
        f'<p class="demand-commitments-footer">'
        f'{html.escape(_PP_PANEL_FOOTER)}</p>'
    )
    parts.append('</section>')
    return ''.join(parts)


def inject_pricing_payment_panel(page: str, data: dict) -> str:
    """Insert the pricing/payment panel after demand commitments, above stats.

    Leaves the hashed inline script and CSP meta tag untouched. Non-manufacturing
    dashboards (no ``pricingPayment`` on ``data``) are unchanged.
    """
    panel = format_pricing_payment_panel(data.get('pricingPayment'))
    if not panel:
        return page
    stats_marker = '<section class="stats-bar" id="statsBar">'
    index = page.find(stats_marker)
    if index == -1:
        raise ValueError('dashboard stats bar is missing')
    return page[:index] + panel + page[index:]


def build_contract_data(state):
    """Score and enrich a pipeline state into the dashboard data object.

    This is the same object embedded in the dashboard. It does not include the
    append-only score audit. ``generate_dashboard_html`` writes that log to its
    own file so this object, and the dashboard security hash, stay unchanged.
    """
    # Prefer structured data from the pipeline nodes; fall back to parsing the
    # LLM markdown when structured lists aren't present (backward compatible).
    cl = _structured_list(state, 'key_clauses_data', 'clauses')
    clauses = _clauses_from_data(cl) if cl else []
    if not clauses:
        clauses = parse_key_clauses(state.get('key_clauses', ''))

    rk = _structured_list(state, 'risk_assessment_data', 'risk_assessment', 'risks')
    risks = _risks_from_data(rk) if rk else []
    if not risks:
        risks = parse_risk_assessment(state.get('risk_assessment_report', ''))

    ac = _structured_list(state, 'recommended_actions_data', 'actions')
    actions = _actions_from_data(ac) if ac else []
    if not actions:
        actions = parse_recommended_actions(state.get('recommended_actions', ''))

    # Collapse duplicate entries the LLM sometimes repeats (same clause/risk/
    # action emitted twice), then renumber clause ids so they stay sequential
    # after any removals. Do this before citations are attached so cited IDs
    # always point at the final clause list rendered in the dashboard.
    clauses = _dedupe(clauses, lambda c: _norm_key(c['clauseType'], c['extractedClause'], c['summary']))
    for i, c in enumerate(clauses, 1):
        c['id'] = f'KC-{i:03d}'
    risks = _dedupe_risks_by_highest_score(risks)
    actions = _dedupe(actions, lambda a: _norm_key(a['clause'], a['action']))

    # Apply the configurable playbook (action band + escalation) and attach the
    # deterministic reasoning + verified source citation to each risk.
    playbook = load_playbook(state.get('contract_type', 'default'))
    _apply_playbook(risks, playbook)
    _attach_reasoning(risks, clauses)

    # Attach a deterministic confidence + human-review signal to each risk and
    # summarize how much of the assessment can be auto-accepted vs needs review.
    reliability = attach_confidence(risks, clauses, playbook, load_calibrator())

    overall_score = compute_risk_score(risks)
    metadata = _build_metadata(state)
    timeline = _build_timeline(metadata)

    data = {
        'metadata': metadata,
        'keyClauses': clauses,
        'riskAssessment': risks,
        'recommendedActions': actions,
        'pipelineStages': [
            {'name': 'Extract Chunks', 'icon': '📄', 'status': 'complete', 'duration': 'done'},
            {'name': 'Embed & Store', 'icon': '🔢', 'status': 'complete', 'duration': 'done'},
            {'name': 'Key Clauses', 'icon': '📋', 'status': 'complete', 'duration': 'done'},
            {'name': 'Risk Assessment', 'icon': '⚠️', 'status': 'complete', 'duration': 'done'},
            {'name': 'Actions', 'icon': '✅', 'status': 'complete', 'duration': 'done'}
        ],
        'timeline': timeline,
        'overallRiskScore': overall_score,
        'weightedRiskScore': compute_weighted_risk_score(risks),
        'topRisks': top_risks(risks, 3),
        'playbookVersion': playbook.get('version', 'builtin'),
        'reliability': reliability,
    }
    inventory = build_inventory_recovery(state, playbook, clauses)
    if inventory is not None:
        data['inventoryRecovery'] = inventory
    demand = build_demand_commitments(state, playbook, clauses)
    if demand is not None:
        data['demandCommitments'] = demand
    pricing = build_pricing_payment(state, playbook, clauses)
    if pricing is not None:
        data['pricingPayment'] = pricing
    return data


def generate_dashboard_html(
    state,
    input_path=None,
    timestamp=None,
    audit_path=None,
    cases_dir=None,
    input_sha256=None,
):
    """
    Main entry point: takes pipeline State dict, returns complete HTML string.

    Args:
        state: dict with keys 'key_clauses' (str), 'risk_assessment_report' (str),
               'recommended_actions' (str). All are markdown/text from LLM output.
               Notebook state also carries ``pdf_path``.
        input_path: contract file to hash into the score audit. Falls back to
               ``state['pdf_path']`` when that file exists.
        timestamp: UTC time ``YYYY-MM-DDTHH:MM:SSZ`` stored on new score records.
               The current UTC second is used when this is omitted.
        audit_path: where to append the score audit. Defaults to a
               ``.score-audit.jsonl`` file next to the contract.
        cases_dir: golden case directory for the manifest hash. A missing
               directory is recorded as ``unavailable``.
        input_sha256: SHA-256 of the contract bytes already analyzed. When this
               is set, the audit stores it instead of hashing ``input_path``
               again. Local analysis passes the digest of the snapshot it read
               before the model calls.

    Returns:
        Complete HTML string for the visualization dashboard. The header shows
        the playbook version, scorer version, and golden-set manifest hash that
        the score audit stores. The audit file itself is separate and is not
        embedded, so the security hash is unchanged.
    """
    data = build_contract_data(state)

    # Read the HTML template
    template_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  'contract_visualization.html')
    with open(template_path) as f:
        template = f.read()

    data_json = json.dumps(data, indent=2, ensure_ascii=False)

    # Escape for safe embedding inside an HTML <script> block. Contract text is
    # attacker-influenceable (it comes from a parsed PDF), so this is required.
    # We follow the OWASP / Flask ``htmlsafe_json_dumps`` pattern and escape every
    # character that could let contract text break out of the script context, as
    # Unicode escapes that JSON.parse still decodes back to the original text:
    #  - '<' and '>' so a literal '</script>' (or any '<...>') cannot close the
    #    <script> element or introduce markup during HTML parsing, before JS runs.
    #  - '&' to avoid ambiguous HTML entities in the embedded source.
    #  - "'" so the payload is also safe if embedded in a single-quoted context.
    #  - U+2028 / U+2029 are valid in JSON but are JS line terminators that would
    #    break the string literal.
    data_json = (data_json
                 .replace('<', '\\u003c')
                 .replace('>', '\\u003e')
                 .replace('&', '\\u0026')
                 .replace("'", '\\u0027')
                 .replace('\u2028', '\\u2028')
                 .replace('\u2029', '\\u2029'))

    # Inject the data into the non-executable JSON data island
    # (<script type="application/json" id="contract-data">). Keeping the data out
    # of the executable <script> lets the page ship a strict, hash-based
    # Content-Security-Policy (the code block stays byte-stable) and follows the
    # OWASP-recommended "JSON in a data island" pattern. Use a function as the
    # replacement so backslashes / group references in contract text are inserted
    # literally (a plain string replacement would interpret '\\1', '\\g', etc.).
    pattern = r'(<script type="application/json" id="contract-data">\n).*?(\n</script>)'
    result, n = re.subn(
        pattern,
        lambda m: f'{m.group(1)}{data_json}{m.group(2)}',
        template,
        flags=re.DOTALL,
    )
    if n != 1:
        raise ValueError(
            f"Expected exactly one contract-data island in the template, found {n}. "
            "The template may have changed; the dashboard cannot be generated safely."
        )

    # One snapshot for the header and for every new score record. A later
    # change to the golden cases or the playbook must not make those disagree.
    fields = reproducibility_fields(data, cases_dir)
    result = inject_reproducibility_stamp(result, fields)
    # Static HTML panel for manufacturing inventory recovery (CRA-02). Leaves
    # the CSP meta tag and hashed inline script byte-identical.
    result = inject_inventory_recovery_panel(result, data)
    # Static HTML panel for manufacturing demand commitments (CRA-03), inserted
    # after the inventory panel and above the stats bar.
    result = inject_demand_commitments_panel(result, data)
    # Static HTML panel for manufacturing pricing/tariff/payment (CRA-04),
    # inserted after the demand panel and above the stats bar.
    result = inject_pricing_payment_panel(result, data)

    _record_dashboard_audit(
        state,
        input_path=input_path,
        timestamp=timestamp,
        audit_path=audit_path,
        cases_dir=cases_dir,
        input_sha256=input_sha256,
        reproducibility=fields,
    )
    return result


# --- Append-only score audit (CRA-01 In-3) and human override (In-4) ---------
# One record is appended per scored risk. A human override appends its own
# later record for the same risk id. That record carries the reviewer, the old
# band, the new band, a non-empty rationale, a timestamp, and the original
# score record id. Nothing in this log rewrites or deletes an earlier record.
# The log is not embedded in the dashboard HTML. The header stamp shows only
# the three reproducibility values this log already stores.

SCORER_VERSION = 'scorer-3x3-1'
# Stored when the notebook download has no golden/cases directory. This is not
# a hash, and it is not the hash of an empty directory.
GOLDEN_MANIFEST_UNAVAILABLE = 'unavailable'
AUDIT_SUFFIX = '.score-audit.jsonl'
AUDIT_EVENTS = ('score', 'override')
AUDIT_FIELDS = (
    'recordId',
    'event',
    'riskId',
    'clauseReference',
    'likelihood',
    'severity',
    'score',
    'playbookVersion',
    'scorerVersion',
    'goldenManifestHash',
    'inputFileSha256',
    'timestamp',
    'rule',
)
# Human-override fields. Score records do not carry these, so an override cannot
# be written by editing the original line. ``oldBand`` is the action band of the
# stored score (the same thresholds as the dashboard, without a later mandatory
# escalation, which the score record does not store).
OVERRIDE_FIELDS = (
    'reviewer',
    'oldBand',
    'newBand',
    'rationale',
    'originalRecordId',
)
ACTION_BANDS = tuple(name for _threshold, name in _BANDS)
_TIMESTAMP_RE = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$')
_SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
_AUDIT_NONEMPTY = (
    'riskId',
    'likelihood',
    'severity',
    'playbookVersion',
    'scorerVersion',
)
# An override may change the score, the matrix inputs, the timestamp, and the
# rule. These fields identify the contract and the scoring setup, so they have
# to match the original score record.
_PROVENANCE_FIELDS = (
    'clauseReference',
    'inputFileSha256',
    'goldenManifestHash',
    'playbookVersion',
    'scorerVersion',
)


def _read_regular_file(path: str) -> bytes:
    """Read a regular file without following a symlink and without writing it."""
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, 'rb') as handle:
        return handle.read()


def file_sha256(path: str) -> str:
    """SHA-256 of a regular file's exact bytes. Does not follow links or write it."""
    return hashlib.sha256(_read_regular_file(path)).hexdigest()


def golden_manifest_hash(cases_dir: str | None = None) -> str:
    """SHA-256 of the sorted golden case files (name and bytes).

    Only ``golden/cases/*.json`` is hashed. Each name and body is length-prefixed
    so one file cannot be rearranged into two. Audit fixtures live elsewhere, so
    committing a fixture does not change this manifest. A missing cases directory
    returns ``unavailable`` rather than the hash of an empty manifest or an error.
    The notebook download does not include ``golden/cases``.
    """
    if cases_dir is None:
        cases_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'golden', 'cases')
    if not os.path.isdir(cases_dir):
        return GOLDEN_MANIFEST_UNAVAILABLE
    digest = hashlib.sha256()
    for name in sorted(os.listdir(cases_dir)):
        if not name.endswith('.json'):
            continue
        name_bytes = name.encode('utf-8')
        body = _read_regular_file(os.path.join(cases_dir, name))
        digest.update(len(name_bytes).to_bytes(4, 'big'))
        digest.update(name_bytes)
        digest.update(len(body).to_bytes(8, 'big'))
        digest.update(body)
    return digest.hexdigest()


def _copy_json(value):
    """Deep copy through JSON so a caller cannot change a stored record."""
    return json.loads(json.dumps(value))


def _require_timestamp(value: object) -> None:
    if not isinstance(value, str) or not _TIMESTAMP_RE.fullmatch(value):
        raise ValueError('timestamp must be YYYY-MM-DDTHH:MM:SSZ')
    try:
        datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ')
    except ValueError:
        raise ValueError('timestamp must be a real UTC time') from None


def _require_matrix_score(record: dict) -> None:
    """A score event must cite the matrix cell that produced its score."""
    severity = record['severity']
    likelihood = record['likelihood']
    score = record['score']
    expected = RISK_MATRIX.get(severity, {}).get(likelihood)
    if score != expected:
        raise ValueError(
            f'score {score} does not match RISK_MATRIX[{severity}][{likelihood}] = {expected}'
        )
    needle = f'RISK_MATRIX[{severity}][{likelihood}] = {score}'
    if needle not in record['rule']['evidence']:
        raise ValueError('rule.evidence must include the matrix cell that produced the score')


def _fields_for(event: str) -> tuple[str, ...]:
    """Field order for one stored line. Score lines stay on ``AUDIT_FIELDS``."""
    if event == 'override':
        return AUDIT_FIELDS[:-1] + OVERRIDE_FIELDS + AUDIT_FIELDS[-1:]
    return AUDIT_FIELDS


def _is_legacy_override(record: dict) -> bool:
    """An override saved before the reviewer fields existed.

    Those lines have only the original score-record fields. Reopening the file
    must keep them as written. A new override cannot use this shape.
    """
    return record.get('event') == 'override' and not any(field in record for field in OVERRIDE_FIELDS)


def _validate_override_shape(record: dict) -> None:
    """Reject an override that has no reviewer, no rationale, or the same band."""
    reviewer = record['reviewer']
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise ValueError('reviewer must be a non-empty string')
    rationale = record['rationale']
    if not isinstance(rationale, str) or not rationale.strip():
        raise ValueError('rationale must be a non-empty string')
    original_id = record['originalRecordId']
    if not isinstance(original_id, str) or not original_id.strip():
        raise ValueError('unknown original record id')
    allowed = ', '.join(ACTION_BANDS)
    old_band = record['oldBand']
    new_band = record['newBand']
    if old_band not in ACTION_BANDS:
        raise ValueError(f'oldBand must be one of {allowed}')
    if new_band not in ACTION_BANDS:
        raise ValueError(f'newBand must be one of {allowed}')
    if new_band == old_band:
        raise ValueError('override band is unchanged')


def _validate_audit_body(record: dict, *, from_replay: bool = False) -> None:
    legacy = from_replay and _is_legacy_override(record)
    required: tuple[str, ...]
    if legacy or record.get('event') not in AUDIT_EVENTS:
        required = AUDIT_FIELDS
    else:
        required = _fields_for(record['event'])
    missing = [field for field in required if field != 'recordId' and field not in record]
    if missing:
        raise ValueError('audit record missing fields: ' + ', '.join(missing))
    if record['event'] not in AUDIT_EVENTS:
        raise ValueError(f'event must be one of {AUDIT_EVENTS}')
    if record['event'] == 'override' and not legacy:
        _validate_override_shape(record)
    _require_timestamp(record['timestamp'])
    manifest = record['goldenManifestHash']
    if manifest != GOLDEN_MANIFEST_UNAVAILABLE and (
        not isinstance(manifest, str) or not _SHA256_RE.fullmatch(manifest)
    ):
        raise ValueError(
            'goldenManifestHash must be a lowercase SHA-256 hex digest or '
            f'{GOLDEN_MANIFEST_UNAVAILABLE!r}'
        )
    digest = record['inputFileSha256']
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        raise ValueError('inputFileSha256 must be a lowercase SHA-256 hex digest')
    if not isinstance(record['clauseReference'], str):
        raise ValueError('clauseReference must be a string')
    for field in _AUDIT_NONEMPTY:
        if not isinstance(record[field], str) or not record[field].strip():
            raise ValueError(f'{field} must be a non-empty string')
    if type(record['score']) is not int or not 0 <= record['score'] <= 10:
        raise ValueError('score must be an integer from 0 to 10')
    rule = record['rule']
    if not isinstance(rule, dict):
        raise ValueError('rule must be an object with id and evidence')
    if not isinstance(rule.get('id'), str) or not rule['id'].strip():
        raise ValueError('rule.id must be a non-empty string')
    evidence = rule.get('evidence')
    if not isinstance(evidence, str) or not evidence.strip():
        raise ValueError('rule.evidence must be a non-empty string')
    if record['event'] == 'score':
        _require_matrix_score(record)


class AuditLog:
    """Append-only list of score records and later override records.

    ``append`` copies the record, assigns the next record id, and stores it.
    There is no update or delete. ``records`` returns copies, so changing a
    returned dict does not change the log. ``append_human_override`` adds one
    override record that points at the original score record.
    """

    def __init__(self) -> None:
        self._records: list[dict] = []

    def records(self) -> list[dict]:
        return [_copy_json(record) for record in self._records]

    def append(self, record: dict) -> dict:
        return self._append(record, from_replay=False)

    def _append(self, record: dict, *, from_replay: bool) -> dict:
        if not isinstance(record, dict):
            raise TypeError('audit record must be a dict')
        if 'recordId' in record:
            raise ValueError('recordId is assigned by the log and cannot be set by the caller')
        stored = _copy_json(record)
        legacy = from_replay and _is_legacy_override(stored)
        _validate_audit_body(stored, from_replay=from_replay)
        same_risk = [item for item in self._records if item['riskId'] == stored['riskId']]
        if stored['event'] == 'score' and any(item['event'] == 'score' for item in same_risk):
            raise ValueError(
                f"score record for {stored['riskId']} already exists; append an override instead"
            )
        if stored['event'] == 'override' and not any(item['event'] == 'score' for item in same_risk):
            raise ValueError(f"override requires a score record for {stored['riskId']}")
        if stored['event'] == 'override':
            _require_matching_provenance(stored, same_risk)
            # An older override line has no original-record link. Leave it as
            # stored. A new override must still point at the score record.
            if not legacy:
                _require_original_link(stored, self._records)
        stored['recordId'] = f'AR-{len(self._records) + 1:03d}'
        fields = AUDIT_FIELDS if legacy else _fields_for(stored['event'])
        ordered = {key: stored[key] for key in fields}
        self._records.append(ordered)
        return _copy_json(ordered)

    def append_human_override(
        self,
        *,
        original_record_id: str,
        reviewer: str,
        new_band: str,
        rationale: str,
        timestamp: str,
        clause_reference: str | None = None,
        input_file_sha256: str | None = None,
    ) -> dict:
        """Append one human override. The original score record is not edited.

        ``oldBand`` is taken from the original score. ``new_band`` must be a
        different action band. A different clause or contract hash is rejected
        by the same provenance check as any other override.
        """
        original = _score_record_by_id(self._records, original_record_id)
        evidence = rationale if isinstance(rationale, str) and rationale.strip() else 'unset'
        body = {
            'event': 'override',
            'riskId': original['riskId'],
            'clauseReference': (
                original['clauseReference'] if clause_reference is None else clause_reference
            ),
            'likelihood': original['likelihood'],
            'severity': original['severity'],
            'score': original['score'],
            'playbookVersion': original['playbookVersion'],
            'scorerVersion': original['scorerVersion'],
            'goldenManifestHash': original['goldenManifestHash'],
            'inputFileSha256': (
                original['inputFileSha256'] if input_file_sha256 is None else input_file_sha256
            ),
            'timestamp': timestamp,
            'reviewer': reviewer,
            'oldBand': _band_for(original['score']),
            'newBand': new_band,
            'rationale': rationale,
            'originalRecordId': original['recordId'],
            'rule': {'id': 'human_override', 'evidence': evidence},
        }
        return self.append(body)

    @classmethod
    def load(cls, path: str) -> "AuditLog":
        """Reopen an append-only log. Earlier lines are not rewritten."""
        raw = _read_regular_file(path)
        log = cls()
        if raw == b'':
            return log
        text = raw.decode('utf-8')
        if not text.endswith('\n'):
            raise ValueError('audit log must be newline-terminated JSON lines')
        # Split only on the newline this writer adds. Clause text may contain
        # U+2028 / U+2029 / U+0085, which str.splitlines() would treat as breaks.
        lines = text.split('\n')[:-1]
        for line in lines:
            if line == '':
                raise ValueError('audit log has a blank line')
            _replay_audit_line(log, line)
        return log

    def write_new(self, path: str, already: int) -> None:
        """Append records added after ``already``. Never rewrites earlier lines."""
        if already < 0 or already > len(self._records):
            raise ValueError('audit write position is outside the log')
        payload = b''.join(_audit_line(record) for record in self._records[already:])
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(path, flags, 0o600)
        try:
            start = os.lseek(fd, 0, os.SEEK_END)
            view = memoryview(payload)
            try:
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise OSError('audit log write made no progress')
                    view = view[written:]
            except OSError:
                os.ftruncate(fd, start)
                raise
        finally:
            os.close(fd)


def _audit_line(record: dict) -> bytes:
    """One JSON line. Line-separator characters stay inside the JSON string."""
    line = json.dumps(record, ensure_ascii=False)
    line = line.replace('\u2028', '\\u2028').replace('\u2029', '\\u2029').replace('\u0085', '\\u0085')
    return (line + '\n').encode('utf-8')


def _replay_audit_line(log: AuditLog, line: str) -> None:
    parsed = json.loads(line)
    if not isinstance(parsed, dict):
        raise ValueError('audit log line must be a JSON object')
    record_id = parsed.pop('recordId', None)
    if not isinstance(record_id, str):
        raise ValueError('audit log line is missing recordId')
    stored = log._append(parsed, from_replay=True)
    if stored['recordId'] != record_id:
        raise ValueError('audit log record ids are not sequential')


def _require_matching_provenance(stored: dict, same_risk: list[dict]) -> None:
    """Reject an override that names the same risk but a different contract or clause."""
    original = next(item for item in same_risk if item['event'] == 'score')
    mismatched = [field for field in _PROVENANCE_FIELDS if stored.get(field) != original.get(field)]
    if mismatched:
        raise ValueError(
            'override provenance does not match the score record for '
            f"{stored['riskId']}: " + ', '.join(mismatched)
        )


def _score_record_by_id(records: list[dict], original_record_id: object) -> dict:
    """Return the score record with this id, or reject an unknown id."""
    if not isinstance(original_record_id, str) or not original_record_id.strip():
        raise ValueError('unknown original record id')
    original = next(
        (
            item for item in records
            if item['recordId'] == original_record_id and item['event'] == 'score'
        ),
        None,
    )
    if original is None:
        raise ValueError(f'unknown original record id: {original_record_id}')
    return original


def _require_original_link(stored: dict, records: list[dict]) -> None:
    """The override must point at the score record for the same risk.

    ``oldBand`` has to be the band of that stored score, so a caller cannot
    rewrite what the original line said.
    """
    original = _score_record_by_id(records, stored.get('originalRecordId'))
    if original['riskId'] != stored['riskId']:
        raise ValueError(f"unknown original record id: {stored.get('originalRecordId')}")
    expected = _band_for(original['score'])
    if stored['oldBand'] != expected:
        raise ValueError(
            f"oldBand {stored['oldBand']} does not match the original score band {expected}"
        )


_REPRO_STAMP_RE = re.compile(
    r'(<p id="reproStamp" class="subtitle">)(.*?)(</p>)',
    re.DOTALL,
)
_REPRO_STAMP_FIELDS = (
    ('playbookVersion', 'Playbook version'),
    ('scorerVersion', 'Scorer version'),
    ('goldenManifestHash', 'Golden-set manifest hash'),
)


def reproducibility_fields(data: dict, cases_dir: str | None = None) -> dict[str, str]:
    """The three values stored on every score audit record.

    ``playbookVersion`` is the playbook version already on the scored dashboard
    data (``builtin`` when that version is missing). ``scorerVersion`` is
    ``SCORER_VERSION``. ``goldenManifestHash`` is ``golden_manifest_hash``,
    including ``unavailable`` when the cases directory is missing.
    """
    return {
        'playbookVersion': str(data.get('playbookVersion') or 'builtin'),
        'scorerVersion': SCORER_VERSION,
        'goldenManifestHash': golden_manifest_hash(cases_dir),
    }


def format_reproducibility_stamp(fields: dict[str, str]) -> str:
    """Escaped header text for the three reproducibility values.

    The values are the audit fields. The labels are fixed. ``html.escape``
    keeps a value from being read as markup.
    """
    parts = [
        f'{label}: {html.escape(str(fields[key]), quote=True)}'
        for key, label in _REPRO_STAMP_FIELDS
    ]
    return '. '.join(parts) + '.'


def inject_reproducibility_stamp(page: str, fields: dict[str, str]) -> str:
    """Replace the header stamp with escaped static HTML.

    Only the first ``<header>`` is edited. This does not touch the hashed
    inline script or the style block.
    """
    text = format_reproducibility_stamp(fields)
    start = page.find('<header')
    end = page.find('</header>', start)
    if start == -1 or end == -1:
        raise ValueError('dashboard header is missing the reproducibility stamp')
    header = page[start:end]
    updated, count = _REPRO_STAMP_RE.subn(
        lambda match: match.group(1) + text + match.group(3),
        header,
        count=1,
    )
    if count != 1:
        raise ValueError('dashboard header is missing the reproducibility stamp')
    return page[:start] + updated + page[end:]


def _reproducibility_snapshot(fields: dict) -> dict[str, str]:
    """Copy the three stamp values so a later change cannot split them."""
    if not isinstance(fields, dict):
        raise TypeError('reproducibility snapshot must be a dict')
    snapshot: dict[str, str] = {}
    for key in ('playbookVersion', 'scorerVersion', 'goldenManifestHash'):
        value = fields[key]
        if not isinstance(value, str):
            raise TypeError(f'{key} must be a string')
        snapshot[key] = value
    return snapshot


def _score_audit_body(
    index, risk, playbook_version, manifest_hash, input_sha256, timestamp, scorer_version,
):
    """One score record for a risk that has already been scored."""
    severity = risk.get('riskLevel', '')
    likelihood = risk.get('likelihood', '')
    score = risk.get('score')
    row = RISK_MATRIX.get(severity, {})
    expected = row.get(likelihood)
    if score != expected:
        raise ValueError(
            f'score {score} does not match RISK_MATRIX[{severity}][{likelihood}] = {expected}'
        )
    entry = (risk.get('playbookRef') or {}).get('id') or 'none'
    return {
        'event': 'score',
        'riskId': f'RK-{index:03d}',
        'clauseReference': str(risk.get('clauseReference', '')),
        'likelihood': likelihood,
        'severity': severity,
        'score': score,
        'playbookVersion': playbook_version,
        'scorerVersion': scorer_version,
        'goldenManifestHash': manifest_hash,
        'inputFileSha256': input_sha256,
        'timestamp': timestamp,
        'rule': {
            'id': 'RISK_MATRIX',
            'evidence': (
                f'RISK_MATRIX[{severity}][{likelihood}] = {score} '
                f'after canonical severity and likelihood. Playbook entry: {entry}.'
            ),
        },
    }


def build_score_audit(
    state,
    input_path: str,
    timestamp: str,
    cases_dir: str | None = None,
    input_sha256: str | None = None,
    reproducibility: dict | None = None,
) -> AuditLog:
    """Append one score record per scored risk.

    ``input_path`` is the contract file for this ``state``. The caller pairs
    them. When ``input_sha256`` is omitted, this function hashes that file and
    does not write it. Pass ``input_sha256`` when those bytes were already read
    for analysis, so a later edit is not recorded in their place. ``timestamp``
    is required (``YYYY-MM-DDTHH:MM:SSZ``) so a test run does not depend on the
    clock. ``reproducibility`` is the playbook version, scorer version, and
    golden-set manifest hash already chosen for this build. When it is set,
    those three values are stored as given and the golden cases are not read
    again.
    """
    _require_timestamp(timestamp)
    if input_sha256 is None:
        digest = file_sha256(input_path)
    elif isinstance(input_sha256, str) and _SHA256_RE.fullmatch(input_sha256):
        digest = input_sha256
    else:
        raise ValueError('input_sha256 must be a lowercase SHA-256 hex digest')
    # Freeze a caller snapshot before scoring reads the playbook again.
    fields = None if reproducibility is None else _reproducibility_snapshot(reproducibility)
    data = build_contract_data(state)
    if fields is None:
        fields = reproducibility_fields(data, cases_dir)
    log = AuditLog()
    for index, risk in enumerate(data['riskAssessment'], start=1):
        log.append(_score_audit_body(
            index=index,
            risk=risk,
            playbook_version=fields['playbookVersion'],
            manifest_hash=fields['goldenManifestHash'],
            input_sha256=digest,
            timestamp=timestamp,
            scorer_version=fields['scorerVersion'],
        ))
    return log


def audit_sidecar_path(output_path: str) -> str:
    """Score-audit file that sits next to a dashboard, outside the HTML."""
    root, _ext = os.path.splitext(output_path)
    return root + AUDIT_SUFFIX


def _utc_timestamp() -> str:
    return datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def _paths_are_same(left: str, right: str) -> bool:
    try:
        return os.path.samefile(left, right)
    except OSError:
        return os.path.realpath(left) == os.path.realpath(right)


def _hashable_contract_path(path: str) -> str:
    """Regular file whose bytes are hashed.

    A symlink is resolved once so a CLI or notebook path that already reads
    through a link can still be audited. ``file_sha256`` then refuses to follow
    any link that remains.
    """
    if not os.path.islink(path):
        return path
    candidate = os.path.realpath(path)
    if not os.path.isfile(candidate):
        raise OSError(f'contract path must be a regular file: {path}')
    return candidate


def _contract_path_for_audit(state, input_path: str | None) -> str | None:
    if input_path is not None:
        if not isinstance(input_path, str) or not input_path:
            raise ValueError('input_path must be the contract file path')
        return input_path
    if isinstance(state, dict):
        candidate = state.get('pdf_path')
        if isinstance(candidate, str) and candidate and os.path.isfile(candidate):
            return candidate
    return None


def _default_audit_path(contract_path: str) -> str:
    directory = os.path.dirname(os.path.abspath(contract_path))
    stem, _ext = os.path.splitext(os.path.basename(contract_path))
    return os.path.join(directory, stem + AUDIT_SUFFIX)


def _prepare_lock_byte(fd: int) -> None:
    """Give a Windows byte-range lock one byte to hold. POSIX locks need none.

    Two processes can both see an empty file and each append a byte. The lock
    is always the first byte, so the extra byte does not weaken it.
    """
    if os.lseek(fd, 0, os.SEEK_END) == 0:
        os.write(fd, b'\0')
    os.lseek(fd, 0, os.SEEK_SET)


def _win_lock(fd: int, mode_name: str) -> None:
    """Byte-range lock. ``mode_name`` is ``LK_LOCK`` or ``LK_UNLCK``."""
    if _msvcrt is None:
        raise OSError('Windows file locking is unavailable')
    # Attribute access fails type-checking here: the Windows msvcrt stub is not
    # available on the Linux type-check run.
    locking = getattr(_msvcrt, 'locking')  # noqa: B009
    locking(fd, getattr(_msvcrt, mode_name), 1)


def _acquire_exclusive_lock(fd: int) -> None:
    """Block until this process holds the lock on ``fd``.

    The Windows lock waits about ten seconds, then raises. The score file is
    left unchanged, so a timed-out build does not reuse a record id.
    """
    if os.name == 'nt':
        _prepare_lock_byte(fd)
        _win_lock(fd, 'LK_LOCK')
        return
    if _fcntl is None:
        raise OSError('POSIX file locking is unavailable')
    _fcntl.flock(fd, _fcntl.LOCK_EX)


def _release_exclusive_lock(fd: int) -> None:
    """Release a lock taken by ``_acquire_exclusive_lock``."""
    if os.name == 'nt':
        os.lseek(fd, 0, os.SEEK_SET)
        _win_lock(fd, 'LK_UNLCK')
        return
    if _fcntl is None:
        raise OSError('POSIX file locking is unavailable')
    _fcntl.flock(fd, _fcntl.LOCK_UN)


class _InterprocessLock:
    """Exclusive lock across processes for one audit sidecar.

    The lock file is kept after the write. Removing it would let a new file
    race with a process that still holds the old one. Closing the descriptor
    releases the lock, including when the process crashes. ``O_NOFOLLOW``
    refuses a symlink at the lock path on systems that support that flag.
    """

    def __init__(self, path: str) -> None:
        self._path = path
        self._fd: int | None = None

    def __enter__(self) -> "_InterprocessLock":
        flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(self._path, flags, 0o600)
        try:
            _acquire_exclusive_lock(fd)
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def __exit__(self, *_exc: object) -> None:
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            _release_exclusive_lock(fd)
        finally:
            os.close(fd)


def _snapshot_sha256(state, input_sha256: str | None) -> str | None:
    """Digest of the bytes already analyzed, when the caller captured one.

    An explicit digest wins. Otherwise a local-model run stores the digest on
    ``state['local_llm']['input_file_sha256']`` from the single read that fed
    the model. A value that is present but not a lowercase SHA-256 digest is
    refused. Callers that did not snapshot still hash the path.
    """
    if input_sha256 is not None:
        return input_sha256
    if not isinstance(state, dict):
        return None
    info = state.get('local_llm')
    if not isinstance(info, dict) or 'input_file_sha256' not in info:
        return None
    snapshot = info.get('input_file_sha256')
    if isinstance(snapshot, str) and _SHA256_RE.fullmatch(snapshot):
        return snapshot
    raise ValueError('input_sha256 must be a lowercase SHA-256 hex digest')


def _record_dashboard_audit(
    state,
    input_path,
    timestamp,
    audit_path,
    cases_dir,
    input_sha256=None,
    reproducibility=None,
) -> None:
    """Append score records for this analysis. Does not touch the HTML."""
    contract_path = _contract_path_for_audit(state, input_path)
    if contract_path is None:
        return
    when = timestamp if timestamp is not None else _utc_timestamp()
    destination = audit_path if audit_path is not None else _default_audit_path(contract_path)
    hashed = _hashable_contract_path(contract_path)
    if _paths_are_same(hashed, destination) or _paths_are_same(contract_path, destination):
        raise ValueError('audit log path must be different from the contract file')
    fresh = build_score_audit(
        state,
        hashed,
        when,
        cases_dir=cases_dir,
        input_sha256=_snapshot_sha256(state, input_sha256),
        reproducibility=reproducibility,
    )
    # Load, check, and append under one lock. O_APPEND only places the write;
    # without this, two builds can read the same history and reuse record ids.
    with _InterprocessLock(destination + '.lock'):
        if os.path.exists(destination):
            log = AuditLog.load(destination)
        else:
            log = AuditLog()
        already = len(log.records())
        seen = {record['riskId']: record for record in log.records() if record['event'] == 'score'}
        for record in fresh.records():
            prior = seen.get(record['riskId'])
            body = {key: value for key, value in record.items() if key != 'recordId'}
            if prior is None:
                log.append(body)
                continue
            # Keep the original score. The same contract and clause with the same
            # score is a re-run. A different contract, clause, or score is refused
            # before any new line is written, so the page is not returned either.
            mismatched = [
                field for field in _PROVENANCE_FIELDS if prior.get(field) != record.get(field)
            ]
            if mismatched:
                raise ValueError(
                    f"score record for {record['riskId']} already exists with different provenance: "
                    + ', '.join(mismatched)
                )
            changed = [
                field for field in ('likelihood', 'severity', 'score', 'rule')
                if prior.get(field) != record.get(field)
            ]
            if changed:
                raise ValueError(
                    f"score record for {record['riskId']} already exists with a different score: "
                    + ', '.join(changed)
                )
        log.write_new(destination, already)


def write_human_override(
    audit_path: str,
    *,
    original_record_id: str,
    reviewer: str,
    new_band: str,
    rationale: str,
    timestamp: str,
    clause_reference: str | None = None,
    input_file_sha256: str | None = None,
) -> dict:
    """Append one human override to an existing score history file.

    Uses the same lock and append-only writer as scoring. A rejected override
    (missing rationale, unknown original id, unchanged band, or a different
    contract or clause) does not add a line. The original score line is never
    rewritten.
    """
    if not os.path.isfile(audit_path):
        raise ValueError(f'unknown original record id: {original_record_id}')
    with _InterprocessLock(audit_path + '.lock'):
        log = AuditLog.load(audit_path)
        already = len(log.records())
        stored = log.append_human_override(
            original_record_id=original_record_id,
            reviewer=reviewer,
            new_band=new_band,
            rationale=rationale,
            timestamp=timestamp,
            clause_reference=clause_reference,
            input_file_sha256=input_file_sha256,
        )
        log.write_new(audit_path, already)
        return stored


if __name__ == '__main__':
    # Demo: generate dashboard with sample data (reads existing HTML template)
    print("generate_dashboard.py - Contract Visualization Generator")
    print("Import and call generate_dashboard_html(state) with pipeline output.")
    print("See module docstring for usage examples.")
