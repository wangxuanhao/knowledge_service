"""Preview or confirm source-backed facts for a completed discovery batch."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from knowledge_service.core.config import load_environment
from knowledge_service.repository import Repository
from knowledge_service.repository.connection import resolve_dsn
from knowledge_service.services.discovery_auto_confirmation import confirm_batch_discovery


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True)
    parser.add_argument('--batch', required=True)
    parser.add_argument('--apply', action='store_true', help='写入通过校验的事实。省略时仅预估。')
    args = parser.parse_args()
    load_environment()
    repo = Repository(resolve_dsn(), bootstrap=False)
    try:
        result = confirm_batch_discovery(repo, args.project, args.batch, apply=args.apply)
    finally:
        repo.close()
    print(json.dumps({'dry_run': not args.apply, **result}, ensure_ascii=False))


if __name__ == '__main__':
    main()
