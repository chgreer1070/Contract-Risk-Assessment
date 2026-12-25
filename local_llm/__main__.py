"""CLI: analyze a contract with a local LM Studio / Ollama model.

    python -m local_llm ping
    python -m local_llm analyze contract.pdf -o dashboard.html
    python -m local_llm analyze contract.txt --provider ollama --model qwen2.5:32b
"""

from __future__ import annotations

import argparse
import os
import sys

from local_llm.client import LocalLLMError, list_models, resolve_endpoint
from local_llm.extract import DEFAULT_MAX_CHARS
from local_llm.pipeline import analyze_contract


def _add_endpoint_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument('--provider', default='lmstudio', help='lmstudio (default) or ollama')
    p.add_argument('--base-url', default=None, help='Override API root (default depends on --provider)')
    p.add_argument('--model', default=None, help='Model id (LM Studio often ignores this if one model is loaded)')
    p.add_argument('--api-key', default=None, help='Optional bearer token (usually unused locally)')
    p.add_argument('--timeout', type=float, default=180.0, help='Seconds to wait per model call')


def _cmd_ping(args: argparse.Namespace) -> int:
    ep = resolve_endpoint(args.provider, args.base_url, args.model, args.api_key)
    print(f'Checking {ep["base_url"]} ...')
    names = list_models(ep['base_url'], ep['api_key'], timeout=args.timeout)
    if names:
        print('Reachable. Models advertised:')
        for name in names:
            print(f'  - {name}')
    else:
        print('Reachable, but no model list was returned. Load a model in LM Studio / Ollama and retry.')
    return 0


def _same_path(left: str, right: str) -> bool:
    """Return True when two CLI paths point at the same filesystem target."""
    try:
        return os.path.samefile(left, right)
    except OSError:
        return os.path.realpath(left) == os.path.realpath(right)


def _cmd_analyze(args: argparse.Namespace) -> int:
    from generate_dashboard import audit_sidecar_path, generate_dashboard_html

    if _same_path(args.input, args.output):
        print('Error: --output must be different from the input contract path.', file=sys.stderr)
        return 2

    state = analyze_contract(
        args.input,
        provider=args.provider,
        base_url=args.base_url,
        model=args.model,
        api_key=args.api_key,
        timeout=args.timeout,
        max_chars=args.max_chars,
        contract_type=args.contract_type,
    )
    info = state.get('local_llm') or {}
    if info.get('truncated'):
        print('Note: the contract was longer than --max-chars and was truncated before sending.')
    n_clauses = len(state.get('key_clauses_data') or [])
    n_risks = len(state.get('risk_assessment_data') or [])
    n_actions = len(state.get('recommended_actions_data') or [])
    print(f'Local model ({info.get("model")} @ {info.get("base_url")}): '
          f'{n_clauses} clauses, {n_risks} risks, {n_actions} actions '
          f'(playbook: {state.get("contract_type", "default")}).')
    if n_clauses == 0 and n_risks == 0:
        print('The model replied, but no structured clauses/risks were parsed. '
              'Try a stronger instruct model or check LM Studio logs.', file=sys.stderr)
        return 2
    # Use the fingerprint taken from the bytes that were analyzed. Hashing the
    # path again would record a file that may have changed during the model calls.
    digest = info.get('input_file_sha256')
    if not isinstance(digest, str):
        print('Error: the analysis did not keep a fingerprint of the contract file.', file=sys.stderr)
        return 1
    audit_path = audit_sidecar_path(args.output)
    try:
        html = generate_dashboard_html(
            state,
            input_path=args.input,
            audit_path=audit_path,
            input_sha256=digest,
        )
    except (OSError, ValueError) as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 1
    with open(args.output, 'w', encoding='utf-8') as f:
        f.write(html)
    print(f'Wrote dashboard to {args.output}')
    print(f'Wrote score audit to {audit_path}')
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description='Analyze a contract with a local LM Studio or Ollama model.',
    )
    sub = ap.add_subparsers(dest='command', required=True)

    ping = sub.add_parser('ping', help='Check that the local model server is reachable')
    _add_endpoint_flags(ping)
    ping.set_defaults(func=_cmd_ping)

    ana = sub.add_parser('analyze', help='Read a contract and write a dashboard HTML file')
    _add_endpoint_flags(ana)
    ana.add_argument('input', help='Path to a .pdf, .txt, or .md contract')
    ana.add_argument('-o', '--output', default='dashboard.html', help='Where to write the dashboard')
    ana.add_argument(
        '--max-chars', type=int, default=DEFAULT_MAX_CHARS,
        help=f'Truncate long contracts to this many characters (default {DEFAULT_MAX_CHARS})',
    )
    ana.add_argument(
        '--contract-type', default=None,
        help='Playbook to apply (e.g. manufacturing). Auto-detected from the text if omitted.',
    )
    ana.set_defaults(func=_cmd_analyze)

    args = ap.parse_args(argv)
    try:
        return int(args.func(args))
    except LocalLLMError as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
