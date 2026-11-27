"""Offline 15-company V2 benchmark. Never calls CRM, Provider or web search.

Usage: python -m prospect_research_benchmark_cli_v2 --input <review.json>
The input MUST contain independent human Gemini/Perplexity/reference ratings;
missing answers fail closed instead of producing invented benchmark scores.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import prospect_research_benchmark_v2 as BENCHMARK


def main(argv: list[str] | None = None) -> int:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input',required=True,help='15 independently reviewed cases JSON')
    args=parser.parse_args(argv)
    try:
        rows=json.loads(Path(args.input).read_text(encoding='utf-8'))
        if not isinstance(rows,list):
            raise ValueError('benchmark input must be a list of 15 cases')
        result=BENCHMARK.strict_acceptance(rows)
    except (ValueError,TypeError,OSError,KeyError) as exc:
        print(json.dumps({'status':'incomplete_or_invalid',
                          'reason':str(exc)},ensure_ascii=False),file=sys.stderr)
        return 2
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return 0 if result['strict_passed'] else 1


if __name__=='__main__':
    sys.exit(main())
