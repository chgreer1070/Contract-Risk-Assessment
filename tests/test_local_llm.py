"""Tests for the local LM Studio / Ollama path (stdlib HTTP stand-in, no real model)."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from local_llm.__main__ import main as cli_main  # noqa: E402
from local_llm.client import (  # noqa: E402
    LocalLLMError,
    chat,
    list_models,
    resolve_endpoint,
)
from local_llm.extract import (
    DEFAULT_MAX_CHARS,  # noqa: E402
    read_contract,  # noqa: E402
)
from local_llm.parse import (  # noqa: E402
    actions_to_md,
    clauses_to_md,
    extract_json_list,
    extract_json_object,
    risks_to_md,
)
from local_llm.pipeline import analyze_contract, infer_contract_type  # noqa: E402

# --------------------------------------------------------------------------- #
# Stand-in OpenAI-compatible server
# --------------------------------------------------------------------------- #

_CLAUSES = [
    {
        'clauseType': 'Limitation of Liability',
        'section': 'Section 8.1',
        'extractedClause': 'Liability is capped at fees paid in the prior 12 months.',
        'summary': 'Recovery is limited to fees paid.',
    }
]
_RISKS = [
    {
        'riskType': 'Limitation of Liability',
        'clauseReference': 'Section 8.1',
        'riskLevel': 'High',
        'likelihood': 'Likely',
        'potentialConsequence': 'Unrecoverable losses above the cap.',
    }
]
_ACTIONS = [
    {
        'clause': 'Section 8.1',
        'riskLevel': 'High',
        'action': 'Negotiate a higher cap.',
    }
]
_META = {
    'title': 'SaaS Agreement',
    'parties': ['Acme', 'CloudServe'],
    'effectiveDate': '2025-02-04',
    'expirationDate': '2028-02-04',
    'contractValue': '$15M',
    'jurisdiction': 'Delaware',
}


def _reply_for(prompt: str) -> str:
    low = prompt.lower()
    if 'strict json' in low or 'effectiveDate' in prompt:
        return 'Here you go:\n' + json.dumps(_META)
    if 'recommended action' in low or 'suggest specific actions' in low:
        return '```json\n' + json.dumps(_ACTIONS) + '\n```'
    if 'potential risks' in low or 'risk assessment' in low:
        return json.dumps(_RISKS)
    return json.dumps(_CLAUSES)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: ARG002
        return

    def do_GET(self):
        if self.path.rstrip('/').endswith('/models'):
            body = json.dumps({'data': [{'id': 'stand-in-model'}]}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get('Content-Length', '0'))
        payload = json.loads(self.rfile.read(length) or b'{}')
        prompt = ''
        try:
            prompt = payload['messages'][0]['content']
        except (KeyError, IndexError, TypeError):
            prompt = ''
        body = json.dumps({
            'choices': [{'message': {'role': 'assistant', 'content': _reply_for(prompt)}}],
        }).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def standin():
    server = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    yield f'http://{host}:{port}/v1'
    server.shutdown()


# --------------------------------------------------------------------------- #
# Endpoint resolution
# --------------------------------------------------------------------------- #

def test_resolve_lmstudio_default(monkeypatch):
    monkeypatch.delenv('CONTRACT_RISK_LLM_BASE_URL', raising=False)
    monkeypatch.delenv('CONTRACT_RISK_LLM_MODEL', raising=False)
    ep = resolve_endpoint('lmstudio')
    assert ep['base_url'] == 'http://127.0.0.1:1234/v1'
    assert ep['model'] == 'local-model'


def test_resolve_ollama_default(monkeypatch):
    monkeypatch.delenv('CONTRACT_RISK_LLM_BASE_URL', raising=False)
    monkeypatch.delenv('CONTRACT_RISK_LLM_MODEL', raising=False)
    ep = resolve_endpoint('ollama')
    assert ep['base_url'] == 'http://127.0.0.1:11434/v1'
    assert ep['model'] == 'llama3.1'


def test_resolve_env_overrides_provider(monkeypatch):
    monkeypatch.setenv('CONTRACT_RISK_LLM_BASE_URL', 'http://10.0.0.5:9000/v1')
    monkeypatch.setenv('CONTRACT_RISK_LLM_MODEL', 'qwen2.5')
    ep = resolve_endpoint('lmstudio')
    assert ep['base_url'] == 'http://10.0.0.5:9000/v1'
    assert ep['model'] == 'qwen2.5'


def test_resolve_unknown_provider_without_url():
    with pytest.raises(LocalLLMError):
        resolve_endpoint('mystery')


def test_resolve_appends_v1_when_missing():
    ep = resolve_endpoint('lmstudio', base_url='http://127.0.0.1:1234', model='x')
    assert ep['base_url'] == 'http://127.0.0.1:1234/v1'


# --------------------------------------------------------------------------- #
# JSON parsing
# --------------------------------------------------------------------------- #

def test_extract_json_list_from_fenced_prose():
    raw = 'Sure.\n```json\n[{"clauseType": "Liability", "summary": "Cap"}]\n```\n'
    items = extract_json_list(raw)
    assert items[0]['clauseType'] == 'Liability'


def test_extract_json_list_empty_on_garbage():
    assert extract_json_list('no json here') == []
    assert extract_json_list('') == []


def test_extract_json_object_from_prose():
    raw = 'Result: {"title": "MSA", "parties": ["A"]}'
    assert extract_json_object(raw)['title'] == 'MSA'


def test_extract_json_object_keeps_object_when_later_prose_has_braces():
    """A valid object must survive a later brace note such as {YYYY-MM-DD}."""
    raw = (
        '{"title": "MSA", "effectiveDate": "2025-01-01", "parties": ["Acme"]}\n'
        'Note: dates use {YYYY-MM-DD}.'
    )
    data = extract_json_object(raw)
    assert data['title'] == 'MSA'
    assert data['effectiveDate'] == '2025-01-01'
    assert data['parties'] == ['Acme']


def test_extract_json_list_keeps_array_when_later_prose_has_brackets():
    """A valid array must survive a later stray } ] that a greedy match would swallow."""
    raw = '[{"clauseType": "Liability", "summary": "Cap"}] trailing } ]'
    items = extract_json_list(raw)
    assert items == [{'clauseType': 'Liability', 'summary': 'Cap'}]


def test_extract_json_list_skips_an_earlier_empty_array():
    raw = 'If none, return [].\n[{"clauseType": "Termination", "summary": "Notice"}]'
    items = extract_json_list(raw)
    assert items[0]['clauseType'] == 'Termination'


def test_extract_json_list_finds_objects_nested_in_another_array():
    wrapped = '[[{"clauseType": "Liability", "summary": "Cap"}]]'
    assert extract_json_list(wrapped) == [{'clauseType': 'Liability', 'summary': 'Cap'}]
    mixed = '[[], [{"clauseType": "Termination", "summary": "Notice"}]]'
    assert extract_json_list(mixed) == [{'clauseType': 'Termination', 'summary': 'Notice'}]


def test_markdown_helpers_roundtrip_keys():
    assert 'Limitation of Liability' in clauses_to_md(_CLAUSES)
    assert 'Section 8.1' in risks_to_md(_RISKS)
    assert 'Negotiate' in actions_to_md(_ACTIONS)


# --------------------------------------------------------------------------- #
# Extract
# --------------------------------------------------------------------------- #

def test_read_contract_txt_and_truncate(tmp_path):
    p = tmp_path / 'c.txt'
    p.write_text('hello contract ' * 20)
    text, truncated = read_contract(str(p), max_chars=20)
    assert truncated is True
    assert len(text) == 20


def test_read_contract_missing():
    with pytest.raises(LocalLLMError):
        read_contract('/no/such/file.txt')


def test_read_pdf_without_library_explains(tmp_path, monkeypatch):
    p = tmp_path / 'c.pdf'
    p.write_bytes(b'%PDF-1.4 fake')
    real_import = __import__

    def fake_import(name, *args, **kwargs):
        if name in ('pdfplumber', 'pypdf'):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr('builtins.__import__', fake_import)
    with pytest.raises(LocalLLMError, match='pdfplumber'):
        read_contract(str(p))


# --------------------------------------------------------------------------- #
# Client + stand-in server
# --------------------------------------------------------------------------- #

def test_list_models_and_chat_against_standin(standin):
    names = list_models(standin)
    assert names == ['stand-in-model']
    reply = chat(
        [{'role': 'user', 'content': 'Extract key clauses from the contract'}],
        base_url=standin,
        model='stand-in-model',
        timeout=5,
    )
    assert extract_json_list(reply)[0]['section'] == 'Section 8.1'


def test_chat_unreachable_is_local_llm_error():
    with pytest.raises(LocalLLMError, match='Could not reach'):
        chat(
            [{'role': 'user', 'content': 'hi'}],
            base_url='http://127.0.0.1:1/v1',
            model='x',
            timeout=0.3,
        )


# --------------------------------------------------------------------------- #
# Pipeline + CLI against the stand-in
# --------------------------------------------------------------------------- #

def test_analyze_contract_end_to_end(tmp_path, standin):
    src = tmp_path / 'msa.txt'
    src.write_text('Section 8.1 Liability is capped at fees paid.')
    state = analyze_contract(str(src), base_url=standin, model='stand-in-model', timeout=5)
    assert len(state['key_clauses_data']) == 1
    assert len(state['risk_assessment_data']) == 1
    assert len(state['recommended_actions_data']) == 1
    assert state['metadata']['title'] == 'SaaS Agreement'
    assert state['local_llm']['model'] == 'stand-in-model'
    assert 'Liability is capped' in state['key_clauses']


def test_cli_ping_and_analyze(tmp_path, standin):
    assert cli_main(['ping', '--base-url', standin, '--timeout', '5']) == 0
    src = tmp_path / 'msa.txt'
    src.write_text('Section 8.1 Liability is capped at fees paid.')
    out = tmp_path / 'dash.html'
    assert cli_main([
        'analyze', str(src), '-o', str(out),
        '--base-url', standin, '--model', 'stand-in-model', '--timeout', '5',
    ]) == 0
    html = out.read_text(encoding='utf-8')
    assert 'contract-data' in html
    assert 'Limitation of Liability' in html
    audit = tmp_path / 'dash.score-audit.jsonl'
    records = [json.loads(line) for line in audit.read_text(encoding='utf-8').splitlines()]
    assert len(records) == 1
    assert records[0]['event'] == 'score'
    assert records[0]['riskId'] == 'RK-001'
    assert records[0]['inputFileSha256'] == _sha256(src)
    assert 'goldenManifestHash' not in html
    assert 'inputFileSha256' not in html


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_cli_analyze_leaves_input_file_byte_identical(tmp_path, standin, capsys, monkeypatch):
    """Running analyze must not change the contract file, even if output points at it."""
    src = tmp_path / 'msa.txt'
    original = b'Section 8.1 Liability is capped at fees paid.\n'
    src.write_bytes(original)
    before = _sha256(src)

    def run(input_path: str, output_path: str | None = None) -> int:
        args = [
            'analyze', input_path,
            '--base-url', standin, '--model', 'stand-in-model', '--timeout', '5',
        ]
        if output_path is not None:
            args.extend(['-o', output_path])
        return cli_main(args)

    def assert_refused(input_path: str, output_path: str | None, contract: Path) -> None:
        digest = _sha256(contract)
        assert run(input_path, output_path) == 2
        assert 'must be different' in capsys.readouterr().err
        assert _sha256(contract) == digest
        assert contract.read_bytes() == original

    out = tmp_path / 'dashboard.html'
    assert run(str(src), str(out)) == 0
    capsys.readouterr()
    assert _sha256(src) == before
    assert src.read_bytes() == original
    assert 'Limitation of Liability' in out.read_text(encoding='utf-8')

    (tmp_path / 'sub').mkdir()
    alias = tmp_path / 'alias.txt'
    alias.symlink_to(src)
    hard = tmp_path / 'hard.txt'
    os.link(src, hard)

    assert_refused(str(src), str(src), src)
    assert_refused(str(src), str(tmp_path / 'sub' / '..' / 'msa.txt'), src)
    assert_refused(str(src), str(alias), src)
    assert_refused(str(src), str(hard), src)
    monkeypatch.chdir(tmp_path)
    assert_refused('msa.txt', str(src.resolve()), src)

    # Default --output is dashboard.html in the working directory.
    nested = tmp_path / 'nested'
    nested.mkdir()
    default_src = nested / 'dashboard.html'
    default_src.write_bytes(original)
    monkeypatch.chdir(nested)
    assert_refused('dashboard.html', None, default_src)


def test_cli_audit_digest_matches_the_bytes_read_before_the_model(tmp_path, monkeypatch):
    """An edit during the first model call must not change the recorded fingerprint."""
    src = tmp_path / 'msa.txt'
    original = b'Section 8.1 Liability is unlimited.\n'
    revised = b'Section 8.1 Liability is capped at fees paid.\n'
    src.write_bytes(original)
    seen = []

    def fake_chat(messages, **_kwargs):
        prompt = messages[0]['content']
        seen.append(prompt)
        if len(seen) == 1:
            src.write_bytes(revised)
        return _reply_for(prompt)

    monkeypatch.setattr('local_llm.pipeline.chat', fake_chat)
    out = tmp_path / 'dash.html'
    code = cli_main([
        'analyze', str(src), '-o', str(out),
        '--base-url', 'http://127.0.0.1:9/v1', '--model', 'mock', '--timeout', '5',
    ])
    assert code == 0
    assert src.read_bytes() == revised
    assert seen
    assert 'unlimited' in seen[0]
    assert 'Liability is capped at fees paid.' not in ''.join(seen)
    audit = tmp_path / 'dash.score-audit.jsonl'
    records = [json.loads(line) for line in audit.read_text(encoding='utf-8').splitlines()]
    assert records
    original_digest = hashlib.sha256(original).hexdigest()
    assert {record['inputFileSha256'] for record in records} == {original_digest}
    assert 'inputFileSha256' not in out.read_text(encoding='utf-8')


def test_cli_refuses_an_audit_when_the_fingerprint_is_missing(tmp_path, monkeypatch, capsys):
    src = tmp_path / 'msa.txt'
    src.write_text('Section 8.1 Liability is unlimited.\n', encoding='utf-8')
    out = tmp_path / 'dash.html'

    def fake_analyze(*_args, **_kwargs):
        return {
            'key_clauses_data': _CLAUSES,
            'risk_assessment_data': _RISKS,
            'recommended_actions_data': _ACTIONS,
            'local_llm': {'model': 'mock', 'base_url': 'http://example', 'truncated': False},
        }

    monkeypatch.setattr('local_llm.__main__.analyze_contract', fake_analyze)
    code = cli_main(['analyze', str(src), '-o', str(out), '--timeout', '5'])
    assert code == 1
    assert 'fingerprint' in capsys.readouterr().err
    assert not out.exists()
    assert not (tmp_path / 'dash.score-audit.jsonl').exists()
    assert src.read_text(encoding='utf-8') == 'Section 8.1 Liability is unlimited.\n'


def test_cli_analyze_missing_file_is_error():
    assert cli_main(['analyze', '/no/such/contract.txt']) == 1


def test_cli_analyze_does_not_write_the_audit_through_a_symlink(tmp_path, standin):
    src = tmp_path / 'msa.txt'
    src.write_text('Section 8.1 Liability is capped at fees paid.', encoding='utf-8')
    out = tmp_path / 'dash.html'
    target = tmp_path / 'keep.txt'
    target.write_text('keep\n', encoding='utf-8')
    audit = tmp_path / 'dash.score-audit.jsonl'
    audit.symlink_to(target)
    code = cli_main([
        'analyze', str(src), '-o', str(out),
        '--base-url', standin, '--model', 'stand-in-model', '--timeout', '5',
    ])
    assert code == 1
    assert not out.exists()
    assert target.read_text(encoding='utf-8') == 'keep\n'
    assert src.read_text(encoding='utf-8') == 'Section 8.1 Liability is capped at fees paid.'


def test_infer_contract_type_manufacturing_vs_default():
    msa = 'MANUFACTURING SERVICES AGREEMENT\nThis Manufacturing Services Agreement is entered into...'
    assert infer_contract_type(msa) == 'manufacturing'
    assert infer_contract_type('SaaS Platform Services Agreement between Acme and CloudServe.') == 'default'
    assert infer_contract_type('') == 'default'


def test_analyze_contract_auto_selects_manufacturing_playbook(tmp_path, standin):
    src = tmp_path / 'msa.txt'
    src.write_text('MANUFACTURING SERVICES AGREEMENT\nSection 8.1 Liability is capped.')
    state = analyze_contract(str(src), base_url=standin, model='stand-in-model', timeout=5)
    assert state['contract_type'] == 'manufacturing'


def test_analyze_contract_explicit_type_overrides_inference(tmp_path, standin):
    src = tmp_path / 'msa.txt'
    src.write_text('MANUFACTURING SERVICES AGREEMENT\nSection 8.1 Liability is capped.')
    state = analyze_contract(
        str(src), base_url=standin, model='stand-in-model', timeout=5,
        contract_type='default',
    )
    assert state['contract_type'] == 'default'


def test_cli_passes_contract_type(tmp_path, standin):
    src = tmp_path / 'msa.txt'
    src.write_text('Section 8.1 Liability is capped at fees paid.')
    out = tmp_path / 'dash.html'
    assert cli_main([
        'analyze', str(src), '-o', str(out),
        '--base-url', standin, '--model', 'stand-in-model', '--timeout', '5',
        '--contract-type', 'manufacturing',
    ]) == 0
    html = out.read_text(encoding='utf-8')
    assert '"playbookVersion": "2026-12-28-cra04"' in html


def test_default_max_chars_covers_a_typical_msa():
    assert DEFAULT_MAX_CHARS >= 140_000
