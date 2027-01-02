import argparse
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from .common import atomic, digest, read, save
from .master import inspect, build
from .drive import Drive, credentials
from .release import snapshot, prepare, publish, verify, restore, adopt_execution_authority
from .transport import stage
from .instance import load_instance


def main(argv=None):
    p=argparse.ArgumentParser(prog='cba-kb')
    p.add_argument('--root',type=Path,default=Path.cwd())
    p.add_argument('--instance-root',type=Path)
    sub=p.add_subparsers(dest='command',required=True)
    sub.add_parser('auth'); sub.add_parser('doctor')
    q=sub.add_parser('workflow-status')
    q.add_argument('--ledger',type=Path,required=True)
    q.add_argument('--registry',type=Path,required=True)
    for cmd in ('validate','build'):
        q=sub.add_parser(cmd); q.add_argument('--master',type=Path,required=True)
        if cmd=='build':
            q.add_argument('--output',type=Path,required=True); q.add_argument('--release-id',required=True)
            q.add_argument('--generated-at',default=None)
    q=sub.add_parser('pull'); q.add_argument('--output',type=Path,required=True)
    q=sub.add_parser('extract')
    q.add_argument('--source',type=Path,required=True)
    q.add_argument('--season',required=True)
    q.add_argument('--adapter')
    q.add_argument('--output',type=Path,required=True)
    q.add_argument('--source-id'); q.add_argument('--source-url')
    q.add_argument('--source-type',default='gdrive')
    q.add_argument('--title'); q.add_argument('--page')
    q.add_argument('--lenient-clubs',action='store_true')
    q=sub.add_parser('facts')
    q.add_argument('--staging',type=Path,action='append',required=True)
    q.add_argument('--master',type=Path,required=True)
    q.add_argument('--output',type=Path,required=True)
    q.add_argument('--release-id',required=True)
    q.add_argument('--generated-at',default=None)
    q=sub.add_parser('domain')
    q.add_argument('--domestic-source',type=Path,required=True)
    q.add_argument('--rights-source',type=Path,required=True)
    q.add_argument('--output',type=Path,required=True)
    q.add_argument('--domestic-source-id',required=True)
    q.add_argument('--rights-source-id',required=True)
    q.add_argument('--lenient-clubs',action='store_true')
    q=sub.add_parser('catalog');q.add_argument('--candidate',type=Path,required=True);q.add_argument('--output',type=Path,required=True)
    q=sub.add_parser('watch');q.add_argument('--output',type=Path,required=True);q.add_argument('--previous-root',type=Path)
    q=sub.add_parser('inbox-scan')
    q=sub.add_parser('inbox-poll')
    q.add_argument('--interval-seconds',type=float,default=30.0)
    q.add_argument('--max-scans',type=int,default=None)
    q=sub.add_parser('archive-status')
    g=q.add_mutually_exclusive_group(required=True)
    g.add_argument('--all',action='store_true')
    g.add_argument('--source-id')
    q=sub.add_parser('archive-query')
    g=q.add_mutually_exclusive_group(required=True)
    g.add_argument('--id'); g.add_argument('--title'); g.add_argument('--keyword')
    # SCOPED PR1: --visibility public is deferred. Kept for CLI compat but
    # rejected with a clear message.
    q.add_argument('--visibility',choices=('local','public'),default='local')
    q=sub.add_parser('drive-discover')
    q.add_argument('--folder-id',required=True)
    q.add_argument('--ledger',type=Path,required=True)
    q.add_argument('--registry',type=Path,default=None)
    q.add_argument('--verify-bytes',action='store_true')
    q.add_argument('--max-bytes-mb',type=float,default=64.0)
    q=sub.add_parser('drive-poll')
    q.add_argument('--ledger',type=Path,required=True)
    q.add_argument('--registry',type=Path,required=True)
    q.add_argument('--state',type=Path,required=True)
    q.add_argument('--verify-bytes',action='store_true')
    q.add_argument('--max-bytes-mb',type=float,default=64.0)
    q.add_argument('--interval',type=float,default=0.0)
    q.add_argument('--max-polls',type=int,default=None)
    q=sub.add_parser('drive-search')
    q.add_argument('--registry',type=Path,required=True)
    q.add_argument('--query',required=True)
    # CF-01 R2: principal is required; search_drive_registry enforces
    # per-file ACL and rejects missing/empty principals. This CLI is a
    # trusted-operator tool: --principal is a declaration, not an
    # authentication proof (see trust-boundary note in drive_search).
    q.add_argument('--principal',required=True)
    q.add_argument('--include-review',action='store_true')
    q.add_argument('--mime-prefix',default=None)
    q.add_argument('--limit',type=int,default=50)
    q=sub.add_parser('drive-build-index')
    q.add_argument('--registry',type=Path,required=True)
    q.add_argument('--index',type=Path,required=True)
    q.add_argument('--texts',type=Path,default=None)
    q=sub.add_parser('drive-search-index')
    q.add_argument('--index',type=Path,required=True)
    q.add_argument('--registry',type=Path,required=True)
    q.add_argument('--query',required=True)
    q.add_argument('--principal',required=True)
    q.add_argument('--limit',type=int,default=50)
    q=sub.add_parser('drive-grant')
    q.add_argument('--registry',type=Path,required=True)
    q.add_argument('--ledger',type=Path,required=True)
    q.add_argument('--file-id',required=True)
    q.add_argument('--approver',required=True)
    q.add_argument('--note',default='')
    q=sub.add_parser('drive-plan-create')
    q.add_argument('--plan',type=Path,required=True)
    q.add_argument('--ops',required=True)
    q=sub.add_parser('drive-plan-approve')
    q.add_argument('--plan',type=Path,required=True)
    q.add_argument('--ledger',type=Path,required=True)
    q.add_argument('--approver',required=True)
    q=sub.add_parser('drive-plan-apply')
    q.add_argument('--plan',type=Path,required=True)
    q.add_argument('--ledger',type=Path,required=True)
    q.add_argument('--registry',type=Path,required=True)
    q.add_argument('--production-go',type=str,default=None,
                   help='Human Production GO reference (required for drive_move ops; '
                        'must be paired with --allowed-folders)')
    q.add_argument('--test-go',type=str,default=None,
                   help='Isolated TEST authorization reference (for M4 testing only; '
                        'mutually exclusive with --production-go; '
                        'must be paired with --allowed-folders)')
    q.add_argument('--allowed-folders',type=str,default=None,
                   help='Comma-separated folder IDs permitted for this operation '
                        '(required with --production-go or --test-go)')
    q.add_argument('--production-folders',type=str,default=None,
                   help='Comma-separated known production folder IDs; TEST mode '
                        'refuses to touch them (defense in depth)')
    q.add_argument('--drive-adapter',type=str,default=None,
                   help='Python import path for Drive adapter factory (e.g., mymod.get_adapter)')
    q=sub.add_parser('drive-plan-verify')
    q.add_argument('--plan',type=Path,required=True)
    q.add_argument('--drive-adapter',type=str,default=None,
                   help='Python import path for Drive adapter factory (for drive_move verify)')
    q=sub.add_parser('document-ingest')
    q.add_argument('--capture-channel',choices=(
        'wechat_browser_clip','ima_file_export','local_file','google_drive_doc'))
    q.add_argument('--source',type=Path)
    q.add_argument('--drive-id')
    q.add_argument('--captured-at')
    q.add_argument('--published-at')
    q.add_argument('--canonical-url')
    q.add_argument('--title')
    q.add_argument('--tag',action='append')
    q.add_argument('--rights-classification',choices=(
        'public','copyrighted','private','unknown'))
    q.add_argument('--public-export-allowed',action='store_true',default=None)
    q.add_argument('--rights-evidence',action='append')
    q.add_argument('--latency-seconds',type=float)
    q=sub.add_parser('document-batch')
    q.add_argument('--manifest',type=Path,required=True)
    q.add_argument('--captured-at')
    q.add_argument('--latency-seconds',type=float)
    q=sub.add_parser('consumer-validate')
    q.add_argument('--config',type=Path,required=True)
    q=sub.add_parser('consumer-project')
    q.add_argument('--input',type=Path,required=True)
    q.add_argument('--output',type=Path,required=True)
    q.add_argument('--release-id',required=True)
    q.add_argument('--as-of',required=True)
    q.add_argument('--provenance',required=True)
    q=sub.add_parser('consumer-profile')
    q.add_argument('--master',type=Path,required=True)
    q.add_argument('--selectors',type=Path,required=True)
    q.add_argument('--output',type=Path,required=True)
    q.add_argument('--release-id',required=True)
    q.add_argument('--as-of',required=True)
    q.add_argument('--generator-sha')
    q.add_argument('--source-master-file-id')
    q=sub.add_parser('consumer-profile-v2')
    q.add_argument('--master',type=Path,required=True)
    q.add_argument('--player-uid',required=True)
    q.add_argument('--identity-registry',type=Path,required=True)
    q.add_argument('--mention-artifact',type=Path,required=True)
    q.add_argument('--events',type=Path)
    q.add_argument('--output',type=Path,required=True)
    q.add_argument('--release-id',required=True)
    q.add_argument('--as-of',required=True)
    q.add_argument('--generator-sha')
    q.add_argument('--source-master-file-id')
    q=sub.add_parser('consumer-name-candidates')
    q.add_argument('--master',type=Path,required=True)
    q.add_argument('--name',required=True)
    q.add_argument('--output',type=Path)
    q=sub.add_parser('consumer-package')
    q.add_argument('--profile',type=Path,required=True)
    q.add_argument('--documents',type=Path,required=True)
    q.add_argument('--sources',type=Path,required=True)
    q.add_argument('--events',type=Path)
    q.add_argument('--authorizations',type=Path)
    q.add_argument('--authorized-evidence',type=Path)
    q.add_argument('--transport-routes',type=Path)
    q.add_argument('--limits',type=Path)
    q.add_argument('--production-manifest',type=Path)
    q.add_argument('--identity-registry',type=Path)
    q.add_argument('--master',type=Path)
    q.add_argument('--output',type=Path,required=True)
    q.add_argument('--release-id',required=True)
    q.add_argument('--as-of',required=True)
    q.add_argument('--provenance',required=True)
    q=sub.add_parser('consumer-acceptance-validate')
    q.add_argument('--golden',type=Path,required=True)
    q.add_argument('--oracle',type=Path)
    q=sub.add_parser('consumer-acceptance-evaluate')
    q.add_argument('--golden',type=Path,required=True)
    q.add_argument('--oracle',type=Path,required=True)
    q.add_argument('--intakes',type=Path,required=True)
    q.add_argument('--matrix',type=Path,required=True)
    q.add_argument('--output',type=Path)
    q=sub.add_parser('consumer-usage-validate')
    q.add_argument('--records',type=Path,required=True)
    q.add_argument('--minimum',type=int,default=10)
    q.add_argument('--next-step-decision',choices=(
        'CONTINUE_V1_8','SPLIT_NEW_REQUIREMENT','HOLD_AND_KEEP_USING'))
    q.add_argument('--output',type=Path)
    q=sub.add_parser('identity-validate')
    q.add_argument('--input',type=Path,required=True)
    sub.add_parser('identity-read')
    q=sub.add_parser('identity-write')
    q.add_argument('--input',type=Path,required=True)
    q.add_argument('--expected-current-sha256')
    q=sub.add_parser('identity-candidates')
    q.add_argument('--name',required=True)
    q=sub.add_parser('identity-coverage-inventory')
    q.add_argument('--master',type=Path,required=True)
    q.add_argument('--identity-registry',type=Path,required=True)
    q.add_argument('--output',type=Path,required=True)
    q=sub.add_parser('identity-coverage-candidates')
    q.add_argument('--master',type=Path,required=True)
    q.add_argument('--identity-registry',type=Path,required=True)
    q.add_argument('--hints',type=Path)
    q.add_argument('--output',type=Path,required=True)
    q=sub.add_parser('identity-review-prepare')
    q.add_argument('--candidates',type=Path,required=True)
    q.add_argument('--output-json',type=Path,required=True)
    q.add_argument('--output-csv',type=Path,required=True)
    q=sub.add_parser('identity-review-validate')
    q.add_argument('--packet',type=Path,required=True)
    q.add_argument('--reviewed-csv',type=Path,required=True)
    q.add_argument('--output',type=Path,required=True)
    q=sub.add_parser('identity-review-apply')
    q.add_argument('--master',type=Path,required=True)
    q.add_argument('--base-registry',type=Path,required=True)
    q.add_argument('--packet',type=Path,required=True)
    q.add_argument('--reviewed-decisions',type=Path,required=True)
    q.add_argument('--output-registry',type=Path,required=True)
    q.add_argument('--output-manifest',type=Path,required=True)
    q.add_argument('--output-ledger',type=Path,required=True)
    q.add_argument('--created-at',required=True)
    q.add_argument('--r2',action='store_true')
    q.add_argument('--provenance-overlay',type=Path)
    q=sub.add_parser('identity-coverage-reconcile')
    q.add_argument('--master',type=Path,required=True)
    q.add_argument('--ledger',type=Path,required=True)
    q.add_argument('--final-registry',type=Path,required=True)
    q.add_argument('--base-registry',type=Path,required=True)
    q.add_argument('--review-packet',type=Path,required=True)
    q.add_argument('--reviewed-decisions',type=Path,required=True)
    q.add_argument('--output',type=Path,required=True)
    q=sub.add_parser('identity-coverage-certify')
    q.add_argument('--master',type=Path,required=True)
    q.add_argument('--base-registry',type=Path,required=True)
    q.add_argument('--final-registry',type=Path,required=True)
    q.add_argument('--review-packet',type=Path,required=True)
    q.add_argument('--reviewed-decisions',type=Path,required=True)
    q.add_argument('--candidate-registry-manifest',type=Path,required=True)
    q.add_argument('--ledger',type=Path,required=True)
    q.add_argument('--output',type=Path,required=True)
    q.add_argument('--r2',action='store_true')
    q.add_argument('--frozen-r2-requirement-file-id')
    q.add_argument('--frozen-r2-requirement-sha256')
    q.add_argument('--r2-freeze-decision-file-id')
    q.add_argument('--r2-freeze-decision-sha256')
    q.add_argument('--created-at')
    q.add_argument('--expected-frozen-r2-requirement-file-id')
    q.add_argument('--expected-frozen-r2-requirement-sha256')
    q.add_argument('--expected-r2-freeze-decision-file-id')
    q.add_argument('--expected-r2-freeze-decision-sha256')
    q=sub.add_parser('identity-web-evidence-discover')
    q.add_argument('--input',type=Path,required=True)
    q.add_argument('--output',type=Path,required=True)
    q=sub.add_parser('identity-web-evidence-collect')
    q.add_argument('--responses',type=Path)
    q.add_argument('--synthetic-responses',action='store_true')
    q.add_argument('--discoveries',type=Path)
    q.add_argument('--output-root',type=Path,required=True)
    q.add_argument('--manifest',type=Path,required=True)
    q.add_argument('--provenance-output',type=Path)
    q.add_argument('--source-tier',required=True)
    q.add_argument('--source-kind',required=True)
    q.add_argument('--extracted-at',required=True)
    q=sub.add_parser('identity-web-evidence-enrich')
    q.add_argument('--candidates',type=Path,required=True)
    q.add_argument('--evidence-manifest',type=Path,required=True)
    q.add_argument('--search-statuses',type=Path,required=True)
    q.add_argument('--association-contexts',type=Path)
    q.add_argument('--bridge-authority',type=Path)
    q.add_argument('--fetch-provenance',type=Path)
    q.add_argument('--output-candidates',type=Path,required=True)
    q.add_argument('--output-conflicts',type=Path,required=True)
    q.add_argument('--output-summary',type=Path,required=True)
    q=sub.add_parser('identity-review-workbook-export')
    q.add_argument('--packet',type=Path,required=True)
    q.add_argument('--evidence-manifest',type=Path,required=True)
    q.add_argument('--groups',type=Path,required=True)
    q.add_argument('--batches',type=Path,required=True)
    q.add_argument('--output',type=Path,required=True)
    q=sub.add_parser('identity-review-workbook-import')
    q.add_argument('--packet',type=Path,required=True)
    q.add_argument('--evidence-manifest',type=Path,required=True)
    q.add_argument('--groups',type=Path,required=True)
    q.add_argument('--batches',type=Path,required=True)
    q.add_argument('--workbook',type=Path,required=True)
    q.add_argument('--group-authority',type=Path)
    q.add_argument('--association-authority',type=Path)
    q.add_argument('--search-statuses',type=Path)
    q.add_argument('--output-csv',type=Path,required=True)
    q=sub.add_parser('mention-validate')
    q.add_argument('--input',type=Path,required=True)
    q=sub.add_parser('mention-build')
    q.add_argument('--documents',type=Path,required=True)
    q.add_argument('--mentions',type=Path,required=True)
    q.add_argument('--authorizations',type=Path)
    q.add_argument('--output',type=Path,required=True)
    q=sub.add_parser('qualification-validate')
    q.add_argument('--ledger',type=Path,required=True)
    q=sub.add_parser('evidence-verify')
    q.add_argument('--ledger-root',type=Path,required=True)
    q.add_argument('--requirement-id',required=True)
    q=sub.add_parser('source-intake')
    q.add_argument('--input',type=Path,required=True)
    q.add_argument('--source-provider',choices=('local_file','google_drive_doc','wechat_browser_clip','ima_file_export','synthetic_fixture'),required=True)
    q.add_argument('--source-locator',required=True)
    q.add_argument('--media-type',default='text/plain')
    q.add_argument('--rights-classification',choices=('public','copyrighted','private','unknown'),default='private')
    q.add_argument('--public-export-allowed',action='store_true',default=False)
    q.add_argument('--output',type=Path,required=True)
    q=sub.add_parser('statement-extract')
    q.add_argument('--input',type=Path)
    q.add_argument('--doc-id')
    q.add_argument('--normalized-document',type=Path)
    q.add_argument('--allow-unnormalized-raw-input',action='store_true',default=False)
    q.add_argument('--identity-registry',type=Path)
    q.add_argument('--person-registry',type=Path)
    q.add_argument('--rights-classification',choices=('public','copyrighted','private','unknown'),default='private')
    q.add_argument('--public-export-allowed',action='store_true',default=False)
    q.add_argument('--time-anchor',default='UNKNOWN')
    q.add_argument('--output',type=Path,required=True)
    q=sub.add_parser('claim-extract')
    q.add_argument('--statements',type=Path,required=True)
    q.add_argument('--claim-text',required=True)
    q.add_argument('--status',choices=('unverified','corroborated','contradicted','superseded','review_required'))
    q.add_argument('--review-reason')
    q.add_argument('--reviewed-by')
    q.add_argument('--transition-authority',type=Path)
    q.add_argument('--output',type=Path,required=True)
    q=sub.add_parser('verification-queue')
    q.add_argument('--queue',type=Path,required=True)
    q.add_argument('--object-type',choices=('claim','statement','actor','source','derived_signal'))
    q.add_argument('--status',choices=('open','resolved'))
    q.add_argument('--output',type=Path)
    q=sub.add_parser('research-view')
    q.add_argument('--player-uid')
    q.add_argument('--name')
    q.add_argument('--statements',type=Path)
    q.add_argument('--claims',type=Path)
    q.add_argument('--queue',type=Path)
    q.add_argument('--unknown',type=Path)
    q.add_argument('--stats',type=Path)
    q.add_argument('--master',type=Path)
    q.add_argument('--format',choices=('json','markdown'),default='json')
    q.add_argument('--output',type=Path,required=True)
    q=sub.add_parser('stats-ingest')
    q.add_argument('--season',required=True)
    q.add_argument('--match-type',default='1')
    q.add_argument('--page-size',type=int,default=50)
    q.add_argument('--max-pages',type=int,default=1)
    q.add_argument('--team-id',type=int)
    q.add_argument('--identity-registry',type=Path)
    q.add_argument('--key')
    q.add_argument('--offline-payload',type=Path)
    q.add_argument('--output',type=Path,required=True)
    q=sub.add_parser('stats-validate')
    q.add_argument('--input',type=Path,required=True)
    q.add_argument('--output',type=Path)
    q=sub.add_parser('ops-sync')
    q.add_argument('--bundles-dir',type=Path,required=True)
    q.add_argument('--output-dir',type=Path,default=None)
    q.add_argument('--registration-snapshots-dir',type=Path,default=None)
    q.add_argument('--published-status',type=Path,default=None)
    q.add_argument('--consumer-manifest',type=Path,default=None)
    q.add_argument('--player-fixtures',type=Path,default=None)
    q.add_argument('--identity-registry',type=Path,default=None)
    q.add_argument('--approved-mentions',type=Path,default=None)
    q.add_argument('--max-external-citations-per-card','--max-external-citations',
                   dest='max_external_citations_per_card',type=int,default=10)
    q.add_argument('--game-logs-dir',type=Path,default=None)
    q.add_argument('--coverage-ledger',type=Path,default=None)
    q.add_argument('--negative-receipts',type=Path,default=None)
    q.add_argument('--dry-run',action='store_true',default=False)
    q=sub.add_parser('build-person-card')
    q.add_argument('--person',required=True)
    q.add_argument('--season',default='2026-2027')
    q.add_argument('--recent-games-window',type=int,default=5)
    q.add_argument('--output-dir',type=Path,default=None)
    q.add_argument('--register-for-sync',action='store_true',default=False)
    q.add_argument('--format',choices=('json','markdown'),default='json')
    q.add_argument('--visibility',choices=('internal_full','public_safe'),default='internal_full')
    q.add_argument('--card-style',choices=('classic','wiki_v240','wiki_v241'),default='classic')
    q.add_argument('--entity-role',default=None)
    q.add_argument('--master-csv',type=Path,default=None)
    q.add_argument('--foreign-csv',type=Path,default=None)
    q.add_argument('--identity-registry',type=Path,default=None)
    q.add_argument('--person-registry',type=Path,default=None)
    q.add_argument('--bio-profiles','--person-bio-profiles',dest='bio_profiles',type=Path,default=None)
    q.add_argument('--story-records',type=Path,default=None)
    q.add_argument('--coach-role-facets',type=Path,default=None)
    q.add_argument('--role-tenures',type=Path,default=None)
    q.add_argument('--timeline-events',type=Path,default=None)
    q.add_argument('--season-stats',type=Path,default=None)
    q.add_argument('--game-logs-dir',type=Path,default=None)
    q.add_argument('--ops-checkpoint',type=Path,default=None)
    q.add_argument('--negative-receipts',type=Path,default=None)
    q=sub.add_parser('export-person-cards')
    q.add_argument('--players',required=True,help='Comma-separated player names/IDs to export')
    q.add_argument('--season',default='2026-2027')
    q.add_argument('--recent-games-window',type=int,default=5)
    q.add_argument('--output-dir',type=Path,required=True)
    q.add_argument('--visibility',choices=('internal_full','public_safe'),default='internal_full')
    q.add_argument('--entity-role',default=None)
    q.add_argument('--master-csv',type=Path,default=None)
    q.add_argument('--foreign-csv',type=Path,default=None)
    q.add_argument('--identity-registry',type=Path,default=None)
    q.add_argument('--season-stats',type=Path,default=None)
    q.add_argument('--game-logs-dir',type=Path,default=None)
    q.add_argument('--ops-checkpoint',type=Path,default=None)
    q.add_argument('--negative-receipts',type=Path,default=None)
    q.add_argument('--game-stats-degraded',action='store_true',default=False)
    q.add_argument('--clean-duplicates',action='store_true',default=False,help='Audit (dry-run in --plan-only) and archive duplicate _CURRENT.md / non-player cards')
    q=sub.add_parser('snowball-query')
    q.add_argument('--person',required=True)
    q.add_argument('--season',default='2026-2027')
    q.add_argument('--job-id',default=None)
    q.add_argument('--owner-id',default=None)
    q.add_argument('--instance-root',type=Path,default=None,dest='snowball_instance_root')
    q.add_argument('--collector-cmd',default=None)
    q.add_argument('--force-refresh',action='store_true',default=False)
    q.add_argument('--freshness-ttl-hours',type=float,default=24.0)
    q.add_argument('--snowball-folder-id',default=None)
    q.add_argument('--forbidden-folder-ids',default=None)
    q.add_argument('--lazy-pull-bundle',action='store_true',default=False,help='Cache-first lazy pull of single cloud_instance_bundle.tar.gz only on cache miss')
    q.add_argument('--bundle-key',default='cloud_instance/cloud_instance_bundle.tar.gz')
    q.add_argument('--format',choices=('json','markdown'),default='json')
    q=sub.add_parser('cloud-state-push')
    q.add_argument('--source-dir',type=Path,required=True)
    q.add_argument('--prefix',default='cloud_instance/')
    q.add_argument('--bundle-key',default='cloud_instance/cloud_instance_bundle.tar.gz')
    q.add_argument('--legacy-multifile',action='store_true',default=False,help='Use legacy per-file snapshot push instead of single-bundle tar.gz')
    q=sub.add_parser('cloud-state-pull')
    q.add_argument('--output-dir',type=Path,required=True)
    q.add_argument('--prefix',default='cloud_instance/')
    q.add_argument('--bundle-key',default='cloud_instance/cloud_instance_bundle.tar.gz')
    q.add_argument('--legacy-multifile',action='store_true',default=False,help='Use legacy per-file snapshot pull instead of single-bundle tar.gz')
    q=sub.add_parser('compact-drive-archive')
    q.add_argument('--history-folder-id',default=None)
    q.add_argument('--active-asset-ids',default=None)
    q.add_argument('--protected-folder-ids',default=None)
    q.add_argument('--active-release-id',default=None)
    q.add_argument('--previous-release-id',default=None)
    q.add_argument('--keep-release-dirs',default=None)
    q.add_argument('--tag',default='v231')
    q.add_argument('--release-status-file',type=Path,default=None)
    q.add_argument('--release-status-file-id',default=None)
    q.add_argument('--manifest-file',type=Path,default=None)
    mode_grp=q.add_mutually_exclusive_group()
    mode_grp.add_argument('--plan-only',action='store_true',default=False,help='Read-only compaction plan (default; 0 remote writes)')
    mode_grp.add_argument('--execute',action='store_true',default=False,help='Pack deterministic cold archive, verify remote sha256, and trash originals')
    q=sub.add_parser('refresh-snowball-cards')
    q.add_argument('--players',required=True,help='Comma-separated player names to rebuild')
    q.add_argument('--season',default='2026-2027')
    q.add_argument('--snowball-folder-id',default=None)
    q.add_argument('--forbidden-folder-ids',default=None)
    q.add_argument('--output-dir',type=Path,default=None)
    q.add_argument('--game-stats-degraded',action='store_true',default=False)
    q.add_argument('--clean-duplicates',action='store_true',default=False,help='Audit (dry-run in --plan-only) and archive duplicate _CURRENT.md / non-player cards')
    ref_grp=q.add_mutually_exclusive_group()
    ref_grp.add_argument('--plan-only',action='store_true',default=False,help='Build cards locally without Drive upsert (default)')
    ref_grp.add_argument('--execute',action='store_true',default=False,help='Build cards and upsert to Drive snowball folder (retiring legacy _unassigned_ cards)')
    q=sub.add_parser('build-club-card')
    q.add_argument('--club',required=True)
    q.add_argument('--seasons',default='2025-2026,2026-2027')
    q.add_argument('--visibility',choices=('internal_full','public_safe'),default='internal_full')
    q.add_argument('--card-style',choices=('classic','wiki_v240','wiki_v241'),default='classic')
    q.add_argument('--organization-profiles',type=Path,default=None)
    q.add_argument('--person-registry',type=Path,default=None)
    q.add_argument('--master-csv',type=Path,default=None)
    q.add_argument('--foreign-csv',type=Path,default=None)
    q.add_argument('--staff-snapshots',type=Path,default=None)
    q.add_argument('--coach-role-facets',type=Path,default=None)
    q.add_argument('--story-records',type=Path,default=None)
    q.add_argument('--roster-ledger',type=Path,default=None)
    q.add_argument('--output-dir',type=Path,default=None)
    q.add_argument('--observed-until',default=None)
    q.add_argument('--format',choices=('json','markdown'),default='json')
    q=sub.add_parser('build-public-site')
    q.add_argument('--club-card',type=Path,required=True)
    q.add_argument('--person-cards-dir',type=Path,required=True)
    q.add_argument('--output-dir',type=Path,required=True)
    q.add_argument('--site-title',default=None)
    q.add_argument('--observed-until',default=None)
    q.add_argument('--base-url',default=None)
    q.add_argument('--story-records',type=Path,default=None)
    q=sub.add_parser('compose-verified-brief')
    q.add_argument('--entity',required=True)
    q.add_argument('--facts',type=Path,required=True)
    q.add_argument('--max-chars',type=int,default=120)
    q.add_argument('--visibility',choices=('internal_full','public_safe'),default='public_safe')
    q.add_argument('--output',type=Path,default=None)
    q=sub.add_parser('draft-wiki-candidates')
    q.add_argument('--sources-dir',type=Path,required=True)
    q.add_argument('--person-registry',type=Path,required=True)
    q.add_argument('--output',type=Path,required=True)
    q.add_argument('--verify-anchors',action='store_true',default=True)
    q.add_argument('--no-verify-anchors',action='store_false',dest='verify_anchors')
    q.add_argument('--evidence-dir',type=Path,default=None)
    q.add_argument('--candidates-file',type=Path,default=None)
    q=sub.add_parser('mcp-serve')
    q.add_argument('--season',default='2026-2027')
    q.add_argument('--legacy-snowball',action='store_true',default=False)
    q.add_argument('--transport',choices=('stdio','streamable-http'),default='stdio')
    q.add_argument('--data-dir',type=Path,default=None)
    q.add_argument('--bundle-tarball',type=Path,default=None)
    q.add_argument('--shard-dir',type=Path,default=None)
    q.add_argument('--r2-shard-prefix',default=None)
    q.add_argument('--reload-ttl-seconds',type=float,default=120.0)
    q.add_argument('--background-poll',action='store_true',default=False)
    q.add_argument('--admin-credential-env',default='CBA_KB_MCP_ADMIN_CREDENTIAL')
    q.add_argument('--clubs',default='')
    q.add_argument('--demand-ledger',type=Path,default=None)
    q.add_argument('--host',default='127.0.0.1')
    q.add_argument('--port',type=int,default=8765)
    q.add_argument('--path',default='/mcp')
    q.add_argument('--acl',type=Path,default=None)
    q.add_argument('--audit-log',type=Path,default=None)
    q=sub.add_parser('social-workbench')
    q.add_argument('action',choices=('export','apply','merge-candidates','ingest-feeds'))
    q.add_argument('--person-registry',type=Path,default=None)
    q.add_argument('--csv',type=Path,default=None)
    q.add_argument('--workbench',type=Path,default=None)
    q.add_argument('--candidates',type=Path,default=None)
    q.add_argument('--feeds-dir',type=Path,default=None)
    q.add_argument('--profiles',type=Path,default=None)
    q.add_argument('--strict-production',action='store_true',default=False)
    q.add_argument('--output',type=Path,required=True)
    q.add_argument('--reference-year',type=int,default=2026)
    q=sub.add_parser('social-bind')
    q.add_argument('--person-uid',required=True)
    q.add_argument('--canonical-name',required=True)
    q.add_argument('--platform',required=True,choices=('DOUYIN','XIAOHONGSHU'))
    q.add_argument('--handle',required=True)
    q.add_argument('--raw-input',required=True)
    q.add_argument('--operator-type',default='ATHLETE_SELF')
    q.add_argument('--account-status',default='HUMAN_VERIFIED')
    q.add_argument('--club',default='')
    q.add_argument('--focus',default='')
    q=sub.add_parser('run-milestone-parity-eval')
    q.add_argument('--calibration-ledger',type=Path,default=None)
    q=sub.add_parser('b5-eval')
    q.add_argument('--questions',type=Path,required=True)
    q.add_argument('--responses',type=Path,required=True)
    q.add_argument('--mode',choices=('split','shared'),default='split')
    q.add_argument('--strict-production',action='store_true',default=False)
    q.add_argument('--min-questions',type=int,default=None)
    q.add_argument('--output',type=Path,default=None)
    q=sub.add_parser('cloud-shards-push')
    q.add_argument('--source-dir',type=Path,required=True)
    q.add_argument('--prefix',default='cloud_shards/')
    q.add_argument('--no-incremental',action='store_true',default=False)
    q.add_argument('--allow-synthetic-stubs',action='store_true',default=False)
    q=sub.add_parser('cloud-shards-pull')
    q.add_argument('--local-dir',type=Path,required=True)
    q.add_argument('--prefix',default='cloud_shards/')
    q.add_argument('--clubs',default='')
    q.add_argument('--no-incremental',action='store_true',default=False)
    for command in ("identity-link", "identity-unmerge"):
        identity = sub.add_parser(command)
        identity.add_argument("--instance-dir", type=Path, required=True)
        identity.add_argument("--operator-acl", type=Path)
        if command == "identity-link":
            identity.add_argument("--link-file", type=Path, required=True)
        else:
            identity.add_argument("--link-id", required=True)
            identity.add_argument("--reason", required=True)
    q=sub.add_parser('refresh-instance-shards')
    q.add_argument('--history-dir', type=Path, action='append', default=[])
    q.add_argument('--instance-dir',type=Path,required=True)
    q.add_argument('--output-dir',type=Path,required=True)
    q.add_argument('--allow-synthetic-stubs',action='store_true',default=False)
    q.add_argument('--no-single-bundle',action='store_true',default=False)
    q.add_argument('--reference-year',type=int,default=2026)
    q.add_argument('--production-floors',action='store_true',default=False)
    q.add_argument('--previous-output-dir',type=Path,default=None)
    q.add_argument('--skip-if-unchanged-batch',action=argparse.BooleanOptionalAction,default=True)
    q.add_argument('--force-rebuild',action='store_true',default=False)
    q.add_argument('--profile-config',type=Path,default=None)
    q.add_argument('--attestation-key-file',type=Path,default=None)
    q.add_argument('--history-snapshot-dir',type=Path,default=None)
    q.add_argument('--cbanet-snapshot-dir',type=Path,default=None)
    q.add_argument('--fiba-snapshot-dir',type=Path,default=None)
    q.add_argument('--tactical-snapshot-dir',type=Path,default=None)
    q=sub.add_parser('export-scored-identity-candidates')
    q.add_argument('--input-dir', type=Path, required=True)
    q.add_argument('--output', type=Path, required=True)
    q.add_argument('--min-score', type=float, default=0.25)
    q.add_argument('--include-retired-clusters', action='store_true', default=False)
    q.add_argument('--clubs', default='')
    q.add_argument('--history-dir', type=Path, action='append', default=[])
    q=sub.add_parser('prune-instance-runtime')
    q.add_argument('--runtime-dir',type=Path,required=True)
    q.add_argument('--keep-generations',type=int,default=3)
    q.add_argument('--keep-backups',type=int,default=2)
    q.add_argument('--apply',action='store_true',default=False)
    q.add_argument('--include-legacy-collector-dirs',action='store_true',default=False)
    q.add_argument('--protect-dir',type=Path,action='append',default=[])
    q.add_argument('--json',action='store_true',default=False)
    q=sub.add_parser('assemble-history-seed')
    q.add_argument('--source',type=Path,required=True)
    q.add_argument('--output',type=Path,required=True)
    q=sub.add_parser('plan'); q.add_argument('--entries',type=Path,required=True); q.add_argument('--release-id',required=True)
    q.add_argument('--status-id',required=True); q.add_argument('--archive-id',required=True)
    q.add_argument('--dependencies',type=Path);q.add_argument('--environment',choices=['sandbox','production'],default='sandbox')
    q.add_argument('--carry-forward-artifacts',action='store_true')
    q.add_argument('--closure',type=Path,help='Frozen canonical/security closure JSON (required for v1.5.4)')
    for cmd in ('publish','verify','restore'):
        q=sub.add_parser(cmd); q.add_argument('--release',type=Path,required=True)
        if cmd in {'publish','verify'}:
            q.add_argument('--execution-authority-id')
            q.add_argument('--execution-authority-sha256')
        if cmd!='verify':q.add_argument('--single-writer',action='store_true')
    q=sub.add_parser('adopt-authority'); q.add_argument('--release',type=Path,required=True)
    q.add_argument('--execution-authority-id',required=True)
    q.add_argument('--execution-authority-sha256',required=True)
    q.add_argument('--reason',default='AUTHORIZED_RELEASE_ENGINEERING_RECOVERY')
    q.add_argument('--single-writer',action='store_true')
    a=p.parse_args(argv); root=a.root.resolve()
    def private_instance():
        return load_instance(root,a.instance_root)
    stage(a.command,'start')
    try:
        if a.command=='auth':
            instance=private_instance()
            credentials(root,interactive=True,credentials_store=instance.credentials_store)
            result={'authorization':'complete'}
        elif a.command=='workflow-status':
            # Unified business flow status (M3, F-06 fix).
            # Infers current stage from ledger events, not just static list.
            from .drive_search import load_registry
            import json as _json
            registry = load_registry(a.registry)
            # Count ledger events by type.
            events = {}
            try:
                with open(a.ledger, encoding="utf-8") as f:
                    for line in f:
                        try:
                            e = _json.loads(line)
                            action = e.get("action", "unknown")
                            events[action] = events.get(action, 0) + 1
                        except (ValueError, KeyError):
                            pass
            except FileNotFoundError:
                pass
            # F-06: Infer current stage from ledger.
            # Stage order: discover → plan → approve → apply → verify
            if events.get("plan_verified"):
                current_stage = "verify"
                next_action = "Complete. Review reports."
            elif events.get("plan_applied") or events.get("apply_completed"):
                current_stage = "apply"
                next_action = "Run drive-plan-verify (verify)"
            elif events.get("plan_approved"):
                current_stage = "approve"
                next_action = "Run drive-plan-apply (apply)"
            elif events.get("plan_created"):
                current_stage = "plan"
                next_action = "Run drive-plan-approve (human approval)"
            elif len(registry) > 0 or events.get("discovered"):
                current_stage = "discover"
                next_action = "Run drive-plan-create (plan)"
            else:
                current_stage = "start"
                next_action = "Run drive-discover or drive-poll (discover)"
            result = {
                "flow": "discover → plan → approve → apply → verify",
                "current_stage": current_stage,
                "next_action": next_action,
                "registry_docs": len(registry),
                "ledger_events": events,
            }
        elif a.command=='doctor':
            from . import __version__
            configured=a.instance_root is not None or bool(os.environ.get('CBA_KB_INSTANCE_ROOT'))
            instance=private_instance() if configured else None
            runtime=instance.read_json('runtime.json') if instance else {}
            production=instance.read_json('production.json') if instance else {}
            result={'engine_version':__version__,'python':__import__('sys').version.split()[0], 'root':str(root),
                    'instance_configured':instance is not None,
                    'oauth_client_present':bool(instance and (instance.credentials_store/'credentials.json').exists()),
                    'oauth_token_present':bool(instance and (instance.credentials_store/'token.json').exists()),
                    'production_enabled':production.get('enabled') is True,
                    'sandbox_folder_id':runtime.get('sandbox_folder_id'),
                    'fact_products':['MASTER.xlsx','CBA_外籍球员注册_SNAPSHOTS.xlsx','CBA_球员注册_EVENTS.xlsx'],
                    'note':'Production target allowlist is enforced from Private Instance config/production.json.'
                        if production.get('enabled') is True else
                        'Production writes stay disabled until config/production.json is enabled for the complete approved target set.'}
        elif a.command=='validate':
            _,result=inspect(a.master)
        elif a.command=='build':
            commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip()
            changes=subprocess.check_output(['git','status','--porcelain'],cwd=root,text=True).strip()
            if changes: raise RuntimeError('Commit working tree before producing a release candidate')
            result=build(a.master,a.output,a.release_id,commit,
                a.generated_at or datetime.now(timezone.utc).isoformat())
        elif a.command=='pull':
            if a.output.exists():raise ValueError('Choose new output directory; inputs are immutable')
            instance=private_instance();drive=Drive(root,instance);mapping=instance.read_json('runtime.json');result={}
            a.output.mkdir(parents=True)
            for name,item in mapping['inputs'].items():
                data,meta=snapshot(drive,item['id'])
                stage('pull',f'{name} {meta["id"]} {meta.get("version")}')
                if meta['mimeType']!=item['mime']: raise ValueError('Input MIME mismatch')
                atomic(a.output/name,data); result[name]={'metadata':meta,'sha256':digest(data)}
                save(a.output/'snapshot.json',result)
        elif a.command=='catalog':
            from .catalog import catalog
            artifacts=catalog(root,a.candidate,a.output,private_instance())
            result={'artifacts':len(artifacts),'unassigned_ids':sum(not e['id'] for e in artifacts),
                    'catalog':str(a.output/'artifact_catalog.json')}
        elif a.command=='watch':
            from .source_watcher import run_planned
            instance=private_instance()
            result=run_planned(instance,a.output,previous_root=a.previous_root)
        elif a.command=='inbox-scan':
            from .inbox_lifecycle import InboxLifecycle
            result=InboxLifecycle(root,private_instance()).scan_once()
        elif a.command=='inbox-poll':
            from .inbox_lifecycle import InboxLifecycle
            result=InboxLifecycle(root,private_instance()).poll(
                a.interval_seconds,max_scans=a.max_scans)
        elif a.command=='archive-status':
            from .inbox_lifecycle import InboxLifecycle
            lifecycle=InboxLifecycle(root,private_instance())
            result=lifecycle.status_all() if a.all else lifecycle.status_source(
                a.source_id)
        elif a.command=='archive-query':
            from .inbox_lifecycle import InboxLifecycle
            for flag in (a.id,a.title,a.keyword):
                if flag is not None and not flag.strip():
                    raise ValueError('ARCHIVE_QUERY_TEXT_REQUIRED')
            # SCOPED PR1: public visibility is deferred.
            if a.visibility == 'public':
                raise ValueError(
                    'ARCHIVE_QUERY_PUBLIC_DEFERRED: automatic public '
                    'authorization is deferred to a future PR; '
                    'use --visibility local')
            result=InboxLifecycle(root,private_instance()).query(
                id=a.id,title=a.title,keyword=a.keyword,
                visibility=a.visibility)
        elif a.command=='drive-discover':
            # READ-ONLY slice: refuses empty folder-id; never writes to Drive.
            if not (a.folder_id or '').strip():
                raise ValueError('FOLDER_ID_REQUIRED')
            if not a.max_bytes_mb or a.max_bytes_mb <= 0:
                raise ValueError('MAX_BYTES_MUST_BE_POSITIVE')
            from .drive_discovery import run_discovery
            instance=private_instance();drive=Drive(root,instance)
            result=run_discovery(
                drive, a.folder_id.strip(), ledger_path=a.ledger,
                registry_path=a.registry, verify_bytes=a.verify_bytes,
                max_bytes=int(a.max_bytes_mb*1024*1024))
        elif a.command=='drive-poll':
            # Incremental poll: Changes API -> per-file discovery -> checkpoint.
            # Read-only; never writes to Drive.
            if not a.max_bytes_mb or a.max_bytes_mb <= 0:
                raise ValueError('MAX_BYTES_MUST_BE_POSITIVE')
            if a.interval < 0:
                raise ValueError('INTERVAL_MUST_BE_NON_NEGATIVE')
            from .drive_poll import DriveChangesSource, poll_once, run_poll_loop
            instance=private_instance();drive=Drive(root,instance)
            source=DriveChangesSource(drive)
            kwargs=dict(registry_path=a.registry, ledger_path=a.ledger,
                        state_path=a.state, verify_bytes=a.verify_bytes,
                        max_bytes=int(a.max_bytes_mb*1024*1024))
            if a.interval > 0:
                result=run_poll_loop(source, drive, interval_seconds=a.interval,
                                     max_polls=a.max_polls, **kwargs)
            else:
                result=poll_once(source, drive, **kwargs)
        elif a.command=='drive-search':
            from .drive_search import load_registry, search_drive_registry
            result=search_drive_registry(
                load_registry(a.registry), a.query, a.principal,
                include_review=a.include_review, mime_prefix=a.mime_prefix,
                limit=a.limit)
        elif a.command=='drive-build-index':
            # Build the persistent keyword index from the registry (titles and optional body texts).
            from .drive_search import load_registry
            from .drive_search_index import build_index, save_index
            texts = None
            if getattr(a, 'texts', None):
                import json as _json
                texts_path = a.texts
                if not texts_path.is_file():
                    raise ValueError(f'TEXTS_FILE_NOT_FOUND: {texts_path}')
                try:
                    texts_data = _json.loads(texts_path.read_text(encoding='utf-8'))
                except (ValueError, UnicodeDecodeError, OSError) as exc:
                    raise ValueError(f'TEXTS_FILE_INVALID: {texts_path}: {exc}') from exc
                if not isinstance(texts_data, dict):
                    raise ValueError(f'TEXTS_FILE_NOT_OBJECT: {texts_path}')
                texts = texts_data
            index=build_index(load_registry(a.registry), texts=texts)
            save_index(a.index, index)
            result={"indexed_docs": len(index["docs"]),
                    "terms": len(index["terms"]),
                    "index": str(a.index)}
        elif a.command=='drive-search-index':
            # Rights-filtered keyword search: index + CURRENT registry.
            # The registry is authoritative; a missing/corrupt registry
            # fails closed (never falls back to index-only).
            from .drive_search import load_registry
            from .drive_search_index import load_index, search_index
            result=search_index(load_index(a.index), a.query,
                                a.principal,
                                registry=load_registry(a.registry),
                                limit=a.limit)
        elif a.command=='drive-grant':
            # Guarded rights grant: explicit approver, ledger-recorded.
            if not (a.approver or '').strip():
                raise ValueError('APPROVER_REQUIRED')
            from .drive_search import grant_rights
            result=grant_rights(
                a.registry, a.ledger, a.file_id.strip(),
                approver=a.approver.strip(), note=a.note)
        elif a.command=='drive-plan-create':
            import json as _json
            from .drive_plan import create_plan, save_plan
            ops=_json.loads(a.ops)
            plan=create_plan(ops)
            save_plan(a.plan, plan)
            result={"plan_id": plan["plan_id"], "ops": len(ops),
                    "plan": str(a.plan)}
        elif a.command=='drive-plan-approve':
            from .drive_plan import approve_plan
            result=approve_plan(a.plan, a.approver, a.ledger)
        elif a.command=='drive-plan-apply':
            from .drive_plan import apply_plan
            from .drive_search import load_registry
            ctx={"registry": load_registry(a.registry)}
            # F-04 fix: Inject drive_adapter and authorization for drive_move.
            # TEST (--test-go) and PRODUCTION (--production-go) are mutually
            # exclusive; both require --allowed-folders.
            if a.production_go:
                ctx["production_go"] = a.production_go
            if getattr(a, 'test_go', None):
                ctx["test_go"] = a.test_go
            if getattr(a, 'allowed_folders', None):
                ctx["allowed_folders"] = [
                    f.strip() for f in a.allowed_folders.split(',')
                    if f.strip()]
            if getattr(a, 'production_folders', None):
                ctx["production_folders"] = [
                    f.strip() for f in a.production_folders.split(',')
                    if f.strip()]
            if a.drive_adapter:
                import importlib
                mod_path, _, attr = a.drive_adapter.rpartition('.')
                if not mod_path:
                    # Try as module-level function
                    mod = importlib.import_module(a.drive_adapter)
                    ctx["drive_adapter"] = mod
                else:
                    mod = importlib.import_module(mod_path)
                    factory = getattr(mod, attr)
                    ctx["drive_adapter"] = factory() if callable(factory) else factory
            result=apply_plan(a.plan, a.ledger, ctx)
        elif a.command=='drive-plan-verify':
            from .drive_plan import verify_plan
            ctx = {}
            if a.drive_adapter:
                import importlib
                mod_path, _, attr = a.drive_adapter.rpartition('.')
                if not mod_path:
                    mod = importlib.import_module(a.drive_adapter)
                    ctx["drive_adapter"] = mod
                else:
                    mod = importlib.import_module(mod_path)
                    factory = getattr(mod, attr)
                    ctx["drive_adapter"] = factory() if callable(factory) else factory
            ok, errors=verify_plan(a.plan, ctx if ctx else None)
            if not ok:
                raise ValueError(f"PLAN_VERIFY_FAILED: {errors}")
            result={"verified": ok, "errors": errors}
        elif a.command in {'document-ingest','document-batch'}:
            from .document_lane import DocumentLane
            if a.command=='document-ingest' and not a.capture_channel:
                raise ValueError('DOCUMENT_CAPTURE_CHANNEL_REQUIRED')
            instance=private_instance()
            lane=DocumentLane(root,instance)
            started=time.perf_counter()
            options={
                'captured_at':a.captured_at,
                'latency_seconds':a.latency_seconds,
            }
            if a.command=='document-batch':
                options['latency_seconds'] = (
                    a.latency_seconds
                    if a.latency_seconds is not None
                    else time.perf_counter()-started
                )
                result=lane.ingest_batch(
                    a.manifest,
                    drive_factory=lambda: Drive(root,instance),
                    **options,
                )
            else:
                if bool(a.source) == bool(a.drive_id):
                    raise ValueError('DOCUMENT_EXACTLY_ONE_SOURCE_REQUIRED')
                if a.source and a.capture_channel not in {
                    'wechat_browser_clip','ima_file_export','local_file',
                }:
                    raise ValueError('DOCUMENT_FILE_CHANNEL_REQUIRED')
                if a.drive_id and a.capture_channel != 'google_drive_doc':
                    raise ValueError('DOCUMENT_DRIVE_CHANNEL_REQUIRED')
                options.update({
                    'capture_channel':a.capture_channel,
                    'published_at':a.published_at,
                    'canonical_url':a.canonical_url,
                    'title':a.title,
                    'tags':a.tag,
                    'rights_classification':a.rights_classification,
                    'public_export_allowed':a.public_export_allowed,
                    'rights_evidence':a.rights_evidence,
                })
                if options['latency_seconds'] is None:
                    options['latency_seconds']=time.perf_counter()-started
                if a.drive_id:
                    result=lane.ingest_drive_document(
                        Drive(root,instance),a.drive_id,**options,
                    )
                else:
                    result=lane.ingest_file(a.source,**options)
        elif a.command=='consumer-validate':
            from .consumer_projection import load_golden_questions, validate_golden_questions
            result=validate_golden_questions(load_golden_questions(a.config))
        elif a.command=='consumer-project':
            from .consumer_projection import project_documents
            documents=json.loads(a.input.read_text())
            result={'documents':project_documents(documents,{
                'release_id':a.release_id,'as_of':a.as_of,
                'provenance':a.provenance,
            })}
            save(a.output,result)
        elif a.command=='consumer-profile':
            from .player_profile import (
                build_profile_from_master,
                load_record_key_selector,
            )
            selectors=load_record_key_selector(a.selectors)
            result=build_profile_from_master(
                a.master,
                record_keys=selectors,
                release_id=a.release_id,
                as_of=a.as_of,
                generator_sha=a.generator_sha,
                source_master_file_id=a.source_master_file_id,
            )
            save(a.output,result)
        elif a.command=='consumer-profile-v2':
            from .document_mentions import load_mention_artifact
            from .player_identity import load_registry
            from .player_profile import build_profile_v2
            instance=private_instance()
            instance_root=Path(instance.root).resolve()
            def private_path(path):
                candidate=Path(path)
                if not candidate.is_absolute():
                    candidate=instance_root/candidate
                candidate=candidate.resolve()
                if not candidate.is_relative_to(instance_root):
                    raise ValueError('PROFILE_V2_PATH_OUTSIDE_PRIVATE_INSTANCE')
                return candidate
            master=private_path(a.master)
            identity_registry=load_registry(
                private_path(a.identity_registry),
            )
            mention_artifact=load_mention_artifact(
                private_path(a.mention_artifact),
            )
            rows,summary=inspect(master)
            event_spec=(
                json.loads(private_path(a.events).read_text())
                if a.events else None
            )
            result=build_profile_v2(
                rows,
                player_uid=a.player_uid,
                identity_registry=identity_registry,
                mention_artifact=mention_artifact,
                release_id=a.release_id,
                as_of=a.as_of,
                source_master_sha256=summary['sha256'],
                event_spec=event_spec,
                generator_sha=a.generator_sha,
                source_master_file_id=a.source_master_file_id,
            )
            save(private_path(a.output),result)
        elif a.command=='consumer-name-candidates':
            from .player_profile import discover_exact_name
            rows,_=inspect(a.master)
            result=discover_exact_name(rows,a.name)
            if a.output:
                save(a.output,result)
        elif a.command=='consumer-package':
            from .player_identity import load_registry
            from .consumer_package import (
                build_consumer_payload,
                build_target_packages,
                payload_bytes,
                validate_package,
                write_packages,
            )
            output=a.output
            if output.exists() and any(output.iterdir()):
                raise ValueError('Choose an empty package output directory')
            profile=read(a.profile)
            authority={}
            if profile.get('profile_version')=='v2.0':
                if not all((a.production_manifest,a.identity_registry,a.master)):
                    raise ValueError('FROZEN_GLOBAL_COUNT_INPUTS_REQUIRED')
                master_rows,master_summary=inspect(a.master)
                if profile.get('source_master_sha256')!=master_summary['sha256']:
                    raise ValueError('PROFILE_MASTER_AUTHORITY_MISMATCH')
                authority={
                    'production_manifest':a.production_manifest.read_bytes(),
                    'identity_registry':load_registry(a.identity_registry),
                    'master_rows':master_rows,
                }
            documents=json.loads(a.documents.read_text())
            sources=json.loads(a.sources.read_text())
            events=json.loads(a.events.read_text()) if a.events else None
            authorizations=(
                json.loads(a.authorizations.read_text())
                if a.authorizations else []
            )
            authorized_evidence=(
                json.loads(a.authorized_evidence.read_text())
                if a.authorized_evidence else []
            )
            transport_routes=(
                json.loads(a.transport_routes.read_text())
                if a.transport_routes else {}
            )
            limits=json.loads(a.limits.read_text()) if a.limits else {}
            payload=build_consumer_payload(
                release_scope={
                    'release_id':a.release_id,
                    'as_of':a.as_of,
                    'provenance':a.provenance,
                },
                profile=profile,
                documents=documents,
                sources=sources,
                event_spec=events,
                **authority,
            )
            packages=build_target_packages(
                payload,
                authorizations=authorizations,
                authorized_evidence=authorized_evidence,
                transport_routes=transport_routes,
                limits=limits,
                **authority,
            )
            for package in packages.values():
                validate_package(package,**authority)
            atomic(output/'canonical_consumer_payload.json',payload_bytes(payload))
            result=write_packages(packages,output/'targets',**authority)
            result['output']=str(output)
        elif a.command=='consumer-acceptance-validate':
            from .consumer_acceptance import load_golden_v2,validate_golden_v2
            golden=load_golden_v2(a.golden,a.oracle)
            oracle=json.loads(a.oracle.read_text()) if a.oracle else None
            result=validate_golden_v2(golden,oracle)
        elif a.command=='consumer-acceptance-evaluate':
            from .consumer_acceptance import (
                evaluate_consumer_acceptance,
                load_golden_v2,
            )
            golden=load_golden_v2(a.golden,a.oracle)
            oracle=json.loads(a.oracle.read_text())
            intakes=read(a.intakes)
            matrix=read(a.matrix)
            result=evaluate_consumer_acceptance(
                golden=golden,
                oracle=oracle,
                intakes=intakes,
                matrix=matrix,
            )
            if a.output:
                save(a.output,result)
        elif a.command=='consumer-usage-validate':
            from .consumer_acceptance import validate_usage_gate
            result=validate_usage_gate(
                read(a.records),
                minimum=a.minimum,
                next_step_decision=a.next_step_decision,
            )
            if a.output:
                save(a.output,result)
        elif a.command in {
            'identity-validate',
            'identity-read',
            'identity-write',
            'identity-candidates',
        }:
            from .player_identity import (
                IdentityStore,
                discover_candidates,
                identity_summary,
                load_registry,
            )
            store=IdentityStore(private_instance())
            if a.command=='identity-validate':
                result=identity_summary(load_registry(a.input))
            else:
                if a.command=='identity-read':
                    result=store.read()
                elif a.command=='identity-candidates':
                    result=discover_candidates(store.read(),a.name)
                else:
                    result=store.write(
                        load_registry(a.input),
                        expected_current_sha256=a.expected_current_sha256,
                    )
        elif a.command.startswith('identity-coverage-') or a.command in {
            'identity-review-prepare',
            'identity-review-validate',
            'identity-review-apply',
        }:
            from .identity_coverage import (
                apply_reviewed_decisions,
                build_candidate_registry_manifest,
                build_coverage_inventory,
                build_coverage_ledger,
                certify_coverage,
                coverage_candidates,
                prepare_review_packet,
                reconcile_coverage,
                review_packet_to_csv,
                verify_r2_certificate_bindings,
                validate_reviewed_csv,
            )
            from .player_identity import (
                load_registry,
                serialize_registry,
            )
            instance=private_instance()
            instance_root=Path(instance.root).resolve()
            def private_path(path):
                candidate=Path(path)
                if not candidate.is_absolute():
                    candidate=instance_root/candidate
                candidate=candidate.resolve()
                if not candidate.is_relative_to(instance_root):
                    raise ValueError(
                        'IDENTITY_COVERAGE_PATH_OUTSIDE_PRIVATE_INSTANCE'
                    )
                return candidate
            if a.command=='identity-coverage-inventory':
                rows,_=inspect(private_path(a.master))
                result=build_coverage_inventory(
                    rows,
                    load_registry(private_path(a.identity_registry)),
                )
                save(private_path(a.output),result)
            elif a.command=='identity-coverage-candidates':
                rows,_=inspect(private_path(a.master))
                hints=(
                    json.loads(private_path(a.hints).read_text())
                    if a.hints else None
                )
                result=coverage_candidates(
                    rows,
                    load_registry(private_path(a.identity_registry)),
                    candidate_hints=hints,
                )
                save(private_path(a.output),result)
            elif a.command=='identity-review-prepare':
                proposals=json.loads(
                    private_path(a.candidates).read_text()
                )
                packet=prepare_review_packet(proposals)
                save(private_path(a.output_json),packet)
                atomic(
                    private_path(a.output_csv),
                    review_packet_to_csv(packet),
                )
                result={
                    'review_packet_sha256':packet[
                        'review_packet_sha256'
                    ],
                    'review_count':len(packet['reviews']),
                }
            elif a.command=='identity-review-validate':
                packet=json.loads(private_path(a.packet).read_text())
                reviewed=validate_reviewed_csv(
                    packet,
                    private_path(a.reviewed_csv).read_bytes(),
                )
                save(private_path(a.output),reviewed)
                result=reviewed
            elif a.command=='identity-review-apply':
                rows,_=inspect(private_path(a.master))
                base_path=private_path(a.base_registry)
                base_registry=load_registry(base_path)
                packet=json.loads(private_path(a.packet).read_text())
                reviewed=json.loads(
                    private_path(a.reviewed_decisions).read_text()
                )
                candidate,groups=apply_reviewed_decisions(
                    rows,
                    base_registry,
                    packet,
                    reviewed,
                )
                candidate_bytes=serialize_registry(candidate)
                candidate_path=private_path(a.output_registry)
                atomic(candidate_path,candidate_bytes)
                ledger=build_coverage_ledger(
                    rows,
                    candidate,
                    packet,
                    reviewed,
                    r2=a.r2,
                    provenance_overlay=(
                        json.loads(
                            private_path(a.provenance_overlay).read_text()
                        )
                        if a.provenance_overlay else None
                    ),
                )
                ledger_path=private_path(a.output_ledger)
                save(ledger_path,ledger)
                manifest=build_candidate_registry_manifest(
                    base_registry_sha256=base_registry[
                        'registry_sha256'
                    ],
                    candidate_registry_sha256=candidate[
                        'registry_sha256'
                    ],
                    master_sha256=digest(private_path(a.master).read_bytes()),
                    master_authority_mode='FILE_SHA256_VERIFIED',
                    master_rows=len(rows),
                    master_unique_record_keys=len({
                        row['record_key'] for row in rows
                    }),
                    review_packet_sha256=packet[
                        'review_packet_sha256'
                    ],
                    reviewed_decisions_sha256=reviewed[
                        'reviewed_decisions_sha256'
                    ],
                    created_at=a.created_at,
                )
                save(private_path(a.output_manifest),manifest)
                result={
                    'candidate_registry_sha256':candidate[
                        'registry_sha256'
                    ],
                    'coverage_ledger_sha256':ledger[
                        'coverage_ledger_sha256'
                    ],
                    'candidate_registry_manifest_sha256':manifest[
                        'candidate_registry_manifest_sha256'
                    ],
                    'new_identity_group_count':len(groups),
                }
            elif a.command=='identity-coverage-reconcile':
                rows,_=inspect(private_path(a.master))
                ledger=json.loads(private_path(a.ledger).read_text())
                packet=json.loads(private_path(a.review_packet).read_text())
                reviewed=json.loads(
                    private_path(a.reviewed_decisions).read_text()
                )
                result=reconcile_coverage(
                    rows,
                    ledger,
                    load_registry(private_path(a.final_registry)),
                    base_registry=load_registry(
                        private_path(a.base_registry)
                    ),
                    review_packet=packet,
                    reviewed_decisions=reviewed,
                )
                save(private_path(a.output),result)
            else:
                rows,summary=inspect(private_path(a.master))
                base_path=private_path(a.base_registry)
                final_path=private_path(a.final_registry)
                packet_path=private_path(a.review_packet)
                decisions_path=private_path(a.reviewed_decisions)
                manifest_path=private_path(
                    a.candidate_registry_manifest
                )
                ledger_path=private_path(a.ledger)
                ledger=json.loads(ledger_path.read_text())
                r2=None
                if a.r2:
                    evidence_tier_counts={}
                    provenance_status_counts={}
                    for entry in ledger['entries']:
                        tier=entry['evidence_tier']
                        provenance=entry['provenance_status']
                        evidence_tier_counts[tier]=(
                            evidence_tier_counts.get(tier,0)+1
                        )
                        provenance_status_counts[provenance]=(
                            provenance_status_counts.get(provenance,0)+1
                        )
                    r2={
                        'frozen_requirement_file_id':a.frozen_r2_requirement_file_id,
                        'frozen_requirement_sha256':a.frozen_r2_requirement_sha256,
                        'freeze_decision_file_id':a.r2_freeze_decision_file_id,
                        'freeze_decision_sha256':a.r2_freeze_decision_sha256,
                        'created_at':a.created_at,
                        'search_enrichment_complete':False,
                        'evidence_tier_counts':evidence_tier_counts,
                        'provenance_status_counts':provenance_status_counts,
                    }
                result=certify_coverage(
                    master_rows=rows,
                    master_sha256=summary['sha256'],
                    master_authority_mode='FILE_SHA256_VERIFIED',
                    base_registry=load_registry(base_path),
                    final_registry=load_registry(final_path),
                    review_packet=json.loads(packet_path.read_text()),
                    reviewed_decisions=json.loads(
                        decisions_path.read_text()
                    ),
                    candidate_registry_manifest=json.loads(
                        manifest_path.read_text()
                    ),
                    coverage_ledger=ledger,
                    r2=r2,
                )
                expected_fields=(
                    a.expected_frozen_r2_requirement_file_id,
                    a.expected_frozen_r2_requirement_sha256,
                    a.expected_r2_freeze_decision_file_id,
                    a.expected_r2_freeze_decision_sha256,
                )
                if any(value is not None for value in expected_fields):
                    if not all(expected_fields):
                        raise ValueError(
                            'R2_BINDING_EXPECTATION_INCOMPLETE',
                        )
                    verify_r2_certificate_bindings(result, {
                        'frozen_r2_requirement_file_id':expected_fields[0],
                        'frozen_r2_requirement_sha256':expected_fields[1],
                        'r2_freeze_decision_file_id':expected_fields[2],
                        'r2_freeze_decision_sha256':expected_fields[3],
                    })
                save(private_path(a.output),result)
        elif a.command.startswith('identity-web-evidence-') or (
            a.command.startswith('identity-review-workbook-')
        ):
            from .identity_web_evidence import (
                build_discovery_record,
                build_evidence_manifest,
                build_fetch_provenance_authority,
                build_batch_plan,
                build_groups,
                collect_evidence_from_responses,
                enrich_candidates,
                export_review_workbook,
                extract_html_claims,
                extract_pdf_claims,
                fetch_official_resource,
                import_review_workbook,
            )
            instance=private_instance()
            instance_root=Path(instance.root).resolve()
            def private_path(path):
                candidate=Path(path)
                if not candidate.is_absolute():
                    candidate=instance_root/candidate
                candidate=candidate.resolve()
                if not candidate.is_relative_to(instance_root):
                    raise ValueError(
                        'IDENTITY_WEB_EVIDENCE_PATH_OUTSIDE_PRIVATE_INSTANCE'
                    )
                return candidate
            if a.command=='identity-web-evidence-discover':
                raw=json.loads(private_path(a.input).read_text())
                records=[]
                for item in raw:
                    records.append(build_discovery_record(**item))
                result=records
                save(private_path(a.output),result)
            elif a.command=='identity-web-evidence-collect':
                if a.responses:
                    if not a.synthetic_responses:
                        raise ValueError(
                            'SYNTHETIC_RESPONSES_FLAG_REQUIRED'
                        )
                    responses=json.loads(
                        private_path(a.responses).read_text()
                    )
                    hydrated=[]
                    for item in responses:
                        item=dict(item)
                        item['body']=private_path(item.pop('body_path')).read_bytes()
                        hydrated.append(item)
                    manifest=collect_evidence_from_responses(
                        hydrated,
                        output_root=private_path(a.output_root),
                        extracted_at=a.extracted_at,
                        source_tier=a.source_tier,
                        source_kind=a.source_kind,
                    )
                elif a.discoveries:
                    discoveries=json.loads(
                        private_path(a.discoveries).read_text()
                    )
                    raw_root=private_path(a.output_root)/'raw'
                    raw_root.mkdir(parents=True,exist_ok=True)
                    items=[]
                    provenance_entries=[]
                    for discovery in discoveries:
                        fetched=fetch_official_resource(
                            discovery['discovered_url'],
                            source_tier=a.source_tier,
                        )
                        body=fetched['content']
                        content_type=fetched['content_type']
                        if content_type.startswith('text/html'):
                            claims=extract_html_claims(body)
                        elif content_type=='application/pdf':
                            claims=extract_pdf_claims(body)
                        else:
                            claims=[]
                        snapshot=raw_root/(digest(body)+'.bin')
                        if not snapshot.exists():
                            atomic(snapshot,body)
                        from .identity_web_evidence import build_evidence_item
                        items.append(build_evidence_item(
                            source_tier=a.source_tier,
                            source_kind=a.source_kind,
                            source_url=fetched['url'],
                            fetched_at=a.extracted_at,
                            http_status=fetched['status'],
                            content_type=content_type,
                            content=body,
                            raw_snapshot_path=str(snapshot),
                            claims=claims,
                            record_keys=[],
                        ))
                        provenance_entries.append({
                            'discovery_id': digest(json.dumps(
                                discovery,
                                ensure_ascii=False,
                                sort_keys=True,
                            ).encode()),
                            'context_reference': discovery.get(
                                'context_reference',
                                discovery['discovered_url'],
                            ),
                            'original_discovered_url': discovery[
                                'discovered_url'
                            ],
                            'redirect_chain': fetched.get(
                                'redirect_chain',
                                [],
                            ),
                            'final_source_url': fetched['url'],
                            'evidence_id': items[-1]['evidence_id'],
                            'content_sha256': items[-1]['content_sha256'],
                            'source_tier': a.source_tier,
                            'source_kind': a.source_kind,
                        })
                    from .identity_web_evidence import build_evidence_manifest
                    manifest=build_evidence_manifest(items)
                    if a.provenance_output:
                        save(
                            private_path(a.provenance_output),
                            build_fetch_provenance_authority(
                                provenance_entries
                            ),
                        )
                else:
                    raise ValueError(
                        'IDENTITY_WEB_EVIDENCE_RESPONSES_OR_DISCOVERIES_REQUIRED'
                    )
                save(private_path(a.manifest),manifest)
                result={
                    'evidence_count':len(manifest['items']),
                    'web_evidence_manifest_sha256':manifest[
                        'web_evidence_manifest_sha256'
                    ],
                }
            elif a.command=='identity-web-evidence-enrich':
                candidates=json.loads(
                    private_path(a.candidates).read_text()
                )
                manifest=json.loads(
                    private_path(a.evidence_manifest).read_text()
                )
                statuses=json.loads(
                    private_path(a.search_statuses).read_text()
                )
                associations=(
                    json.loads(
                        private_path(a.association_contexts).read_text()
                    )
                    if a.association_contexts else None
                )
                bridges=(
                    json.loads(
                        private_path(a.bridge_authority).read_text()
                    )
                    if a.bridge_authority else None
                )
                provenance=(
                    json.loads(
                        private_path(a.fetch_provenance).read_text()
                    )
                    if a.fetch_provenance else None
                )
                strong_potential=any(
                    any(
                        claim['claim_type'] in {
                            'OFFICIAL_SOURCE_DECLARED_PERSON_ID',
                            'OFFICIAL_BIRTH_DATE',
                        }
                        for claim in item['claims']
                    )
                    for item in manifest['items']
                )
                if strong_potential and (
                    associations is None
                    or bridges is None
                    or provenance is None
                ):
                    raise ValueError(
                        'STRONG_EVIDENCE_REQUIRES_ASSOCIATION_AND_BRIDGE_AUTHORITY'
                    )
                enriched=enrich_candidates(
                    candidates,
                    evidence_manifest=manifest,
                    search_statuses=statuses,
                    association_contexts=associations,
                    bridge_authority=bridges,
                    fetch_provenance_authority=provenance,
                )
                conflicts=[{
                    'record_key':item['record_key'],
                    'conflict_class':reason,
                } for item in enriched for reason in item['conflict_reasons']]
                summary={
                    'candidate_count':len(enriched),
                    'conflict_count':len(conflicts),
                    'evidence_class_counts':{
                        evidence_class:sum(
                            item['evidence_class']==evidence_class
                            for item in enriched
                        )
                        for evidence_class in sorted({
                            item['evidence_class'] for item in enriched
                        })
                    },
                }
                save(private_path(a.output_candidates),enriched)
                save(private_path(a.output_conflicts),conflicts)
                save(private_path(a.output_summary),summary)
                result=summary
            elif a.command=='identity-review-workbook-export':
                packet=json.loads(private_path(a.packet).read_text())
                manifest=json.loads(
                    private_path(a.evidence_manifest).read_text()
                )
                groups=json.loads(private_path(a.groups).read_text())
                batches=json.loads(private_path(a.batches).read_text())
                output=export_review_workbook(
                    private_path(a.output),
                    packet=packet,
                    evidence_manifest=manifest,
                    groups=groups,
                    batches=batches,
                )
                result={'workbook':str(output)}
            else:
                packet=json.loads(private_path(a.packet).read_text())
                manifest=json.loads(
                    private_path(a.evidence_manifest).read_text()
                )
                groups=json.loads(private_path(a.groups).read_text())
                batches=json.loads(private_path(a.batches).read_text())
                output=import_review_workbook(
                    private_path(a.workbook),
                    packet=packet,
                    evidence_manifest=manifest,
                    groups=groups,
                    batches=batches,
                    group_authority=(
                        json.loads(
                            private_path(a.group_authority).read_text()
                        )
                        if a.group_authority else None
                    ),
                    association_authority=(
                        json.loads(
                            private_path(a.association_authority).read_text()
                        )
                        if a.association_authority else None
                    ),
                    search_statuses=(
                        json.loads(
                            private_path(a.search_statuses).read_text()
                        )
                        if a.search_statuses else None
                    ),
                )
                atomic(private_path(a.output_csv),output)
                result={
                    'output_csv':str(private_path(a.output_csv)),
                    'sha256':digest(output),
                }
        elif a.command.startswith('mention-'):
            from .document_mentions import (
                build_mention_artifact,
                load_mention_artifact,
                mention_summary,
                serialize_mention_artifact,
            )
            instance=private_instance()
            instance_root=Path(instance.root).resolve()
            def private_path(path):
                candidate=Path(path)
                if not candidate.is_absolute():
                    candidate=instance_root/candidate
                candidate=candidate.resolve()
                if not candidate.is_relative_to(instance_root):
                    raise ValueError('MENTION_PATH_OUTSIDE_PRIVATE_INSTANCE')
                return candidate
            if a.command=='mention-validate':
                result=mention_summary(load_mention_artifact(private_path(a.input)))
            else:
                documents=json.loads(private_path(a.documents).read_text())
                mentions=json.loads(private_path(a.mentions).read_text())
                authorizations=(
                    json.loads(private_path(a.authorizations).read_text())
                    if a.authorizations else None
                )
                artifact=build_mention_artifact(
                    documents,
                    mentions,
                    authorizations=authorizations,
                )
                output=private_path(a.output)
                if output.exists():
                    raise ValueError('MENTION_OUTPUT_EXISTS')
                atomic(output,serialize_mention_artifact(artifact))
                result=mention_summary(artifact)
                result['output']=str(output)
        elif a.command=='qualification-validate':
            from .operational_qualification import validate_ledger
            result=validate_ledger(read(a.ledger))
        elif a.command=='evidence-verify':
            from .evidence_ledger import verify_runtime_ledger
            result=verify_runtime_ledger(a.ledger_root,a.requirement_id)
        elif a.command=='extract':
            from . import facts as definitions
            from .adapters import adapter_for
            from .aliases import Clubs
            if a.output.exists():raise ValueError('Choose a new staging directory')
            module=adapter_for(a.adapter,a.source)
            source={'id':a.source_id,'type':a.source_type,'page':a.page,
                    'url':a.source_url or (f'https://drive.google.com/file/d/{a.source_id}/view' if a.source_id else None)}
            clubs=Clubs(root,strict=not a.lenient_clubs)
            options={'title':a.title} if module.__name__.endswith('foreign_image') else {}
            records=module.extract(a.source,a.season,source,clubs=clubs,strict=not a.lenient_clubs,**options)
            summary={}
            for name,check in (('domestic',definitions.validate_domestic),
                               ('snapshots',definitions.validate_snapshots),
                               ('events',definitions.validate_events)):
                if records.get(name):summary[name]=check(records[name])
            a.output.mkdir(parents=True)
            save(a.output/'records.json',{'adapter':module.__name__.rsplit('.',1)[-1],'season':a.season,
                                          'source':source,'records':records,'report':records.get('report'),
                                          'summary':summary,'clubs':clubs.report()})
            result={'adapter':module.__name__.rsplit('.',1)[-1],'summary':summary,
                    'report':records.get('report'),'unresolved_clubs':clubs.report()['unresolved'],
                    'staging':str(a.output/'records.json')}
        elif a.command=='facts':
            from .build_facts import build as build_products, collect
            commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip()
            changes=subprocess.check_output(['git','status','--porcelain'],cwd=root,text=True).strip()
            if changes: raise RuntimeError('Commit working tree before producing a release candidate')
            baseline_rows,baseline_summary=inspect(a.master)
            result=build_products(collect(a.staging),baseline_rows,baseline_summary,a.output,a.release_id,
                commit,a.generated_at or datetime.now(timezone.utc).isoformat())
        elif a.command=='domain':
            from .aliases import Clubs
            from .domain_xlsx import write as write_domain
            from .registration_domain import parse_domestic_movement, parse_foreign_rights, validate_domain
            if a.output.exists() or a.output.with_suffix('.validation.json').exists():
                raise ValueError('Choose a new candidate workbook path')
            clubs=Clubs(root, strict=not a.lenient_clubs)
            domestic_source={'id':a.domestic_source_id,
                             'url':f'https://drive.google.com/file/d/{a.domestic_source_id}/view',
                             'type':'gdrive'}
            rights_source={'id':a.rights_source_id,
                           'url':f'https://drive.google.com/file/d/{a.rights_source_id}/view',
                           'type':'gdrive'}
            records={}
            records.update(parse_domestic_movement(a.domestic_source.read_text(),domestic_source,clubs))
            foreign_records=parse_foreign_rights(a.rights_source.read_text(),rights_source,clubs)
            for key,value in foreign_records.items():
                if key == 'report':
                    continue
                records.setdefault(key,[]).extend(value)
            summary=validate_domain(records)
            write_domain(a.output,records)
            result={'candidate_workbook':str(a.output),'summary':summary,
                    'status':'CANDIDATE_PARTIAL','production_eligible':False,
                    'unresolved_clubs':clubs.report()['unresolved'],
                    'pending_sources':['2020-2021 foreign PNG','2022-2023 foreign PNG'],
                    'remaining_scope':['Complete window coverage and domestic correction lifecycle',
                                       'Bayi detail enrichment and baseline domestic MASTER merge',
                                       '2023-2024 media snapshot; foreign usage activation and cancellation integration',
                                       'Native Sheet authoritative read/build/publish integration'],
                    'parser_reports':{'domestic':records.get('report'), 'foreign':foreign_records.get('report')}}
            save(a.output.with_suffix('.validation.json'),result)
        elif a.command=='source-intake':
            from .source_intake import normalize_source_payload
            raw_bytes = a.input.read_bytes()
            envelope, _ = normalize_source_payload(
                raw_bytes,
                source_provider=a.source_provider,
                source_item_id_or_locator=a.source_locator,
                media_type=a.media_type,
                rights={
                    'classification': a.rights_classification,
                    'public_export_allowed': a.public_export_allowed,
                    'evidence': [],
                },
                raw_ref=str(a.input),
            )
            save(a.output, envelope)
            result = envelope
        elif a.command=='statement-extract':
            from .document_lane import doc_id as compute_doc_id
            from .source_intake import validate_normalized_document, SourceIntakeError
            from .statement import extract_statements_from_text, verify_document_binding

            norm_artifact_path = a.normalized_document
            if not norm_artifact_path and a.input:
                try:
                    loaded = json.loads(a.input.read_text(encoding='utf-8'))
                    if isinstance(loaded, dict) and ('normalized_document' in loaded or 'doc_id' in loaded or 'normalized_text' in loaded):
                        norm_artifact_path = a.input
                except Exception:
                    pass

            if norm_artifact_path:
                try:
                    norm_data = json.loads(norm_artifact_path.read_text(encoding='utf-8'))
                except Exception as exc:
                    raise RuntimeError(f"NORMALIZED_DOCUMENT_JSON_INVALID: {exc}") from exc

                if isinstance(norm_data, dict) and 'normalized_document' in norm_data:
                    candidate_doc = norm_data['normalized_document']
                elif isinstance(norm_data, dict):
                    candidate_doc = norm_data
                else:
                    raise RuntimeError("NORMALIZED_DOCUMENT_FORMAT_INVALID: artifact must be a JSON object")

                try:
                    validated_doc = validate_normalized_document(candidate_doc)
                except SourceIntakeError as exc:
                    raise RuntimeError(f"NORMALIZED_DOCUMENT_SCHEMA_INVALID: {exc}") from exc

                if a.doc_id and a.doc_id != validated_doc["doc_id"]:
                    raise RuntimeError(f"DOC_ID_MISMATCH: CLI argument {a.doc_id} != artifact doc_id {validated_doc['doc_id']}")

                target_doc_id = validated_doc["doc_id"]
                content = validated_doc["normalized_text"]

                artifact_rights = validated_doc.get('rights') or {}
                rights_class = a.rights_classification if a.rights_classification != 'private' else artifact_rights.get('classification', a.rights_classification)
                public_export = a.public_export_allowed if a.public_export_allowed else artifact_rights.get('public_export_allowed', False)
                evidence = artifact_rights.get('evidence', [])
                rights = {
                    'classification': rights_class,
                    'public_export_allowed': public_export,
                    'evidence': evidence,
                }
                provenance = validated_doc.get('provenance') or {'source_provider': validated_doc.get('source_provider', 'unknown')}
            elif a.allow_unnormalized_raw_input:
                if not a.input:
                    raise RuntimeError("INPUT_REQUIRED_FOR_LEGACY_RAW_MODE")
                content = a.input.read_text(encoding='utf-8')
                target_doc_id = a.doc_id or compute_doc_id(content)
                verify_document_binding(content, target_doc_id)
                rights = {
                    'classification': a.rights_classification,
                    'public_export_allowed': a.public_export_allowed,
                    'evidence': [],
                }
                provenance = None
            else:
                raise RuntimeError("UNNORMALIZED_RAW_INPUT_FORBIDDEN: statement-extract on the v1.9 contract path requires a normalized document artifact (--normalized-document or JSON artifact input). Use source-intake first, or specify --allow-unnormalized-raw-input for legacy testing.")

            id_reg = json.loads(a.identity_registry.read_text(encoding='utf-8')) if a.identity_registry else None
            pr_reg = json.loads(a.person_registry.read_text(encoding='utf-8')) if a.person_registry else None
            statements = extract_statements_from_text(
                content,
                doc_id=target_doc_id,
                identity_registry=id_reg,
                person_registry=pr_reg,
                rights=rights,
                provenance=provenance,
                default_time_anchor=a.time_anchor,
            )
            save(a.output, statements)
            result = {'statements_count': len(statements), 'output': str(a.output)}
        elif a.command=='claim-extract':
            from .claim import create_claim_from_statements
            stmts = json.loads(a.statements.read_text(encoding='utf-8'))
            auth = None
            if a.transition_authority:
                auth = json.loads(a.transition_authority.read_text(encoding='utf-8'))
            elif a.status in {'corroborated', 'contradicted', 'superseded'}:
                raise RuntimeError("CLAIM_AUTHORITY_REQUIRED: Promotion to strong status requires --transition-authority")
            prov = {'reviewed_by': a.reviewed_by} if a.reviewed_by else None
            claim = create_claim_from_statements(
                a.claim_text,
                stmts,
                status=a.status,
                review_reason=a.review_reason,
                provenance=prov,
                transition_authority=auth,
            )
            save(a.output, claim)
            result = claim
        elif a.command=='verification-queue':
            from .verification_queue import VerificationQueue
            vq = VerificationQueue.load(a.queue)
            items = vq.list_items(object_type=a.object_type, status=a.status)
            result = {'items': items, 'count': len(items)}
            if a.output:
                save(a.output, result)
        elif a.command=='research-view':
            from .research_view import ResearchView
            stmts = json.loads(a.statements.read_text(encoding='utf-8')) if a.statements else []
            clms = []
            if a.claims:
                claim_data = json.loads(a.claims.read_text(encoding='utf-8'))
                if isinstance(claim_data, list):
                    clms = claim_data
                elif isinstance(claim_data, dict):
                    clms = [claim_data]
                else:
                    raise ValueError('Expected claim object or list in claims input')
            v_items = []
            if a.queue:
                from .verification_queue import VerificationQueue
                v_items = VerificationQueue.load(a.queue).list_items()
            u_items = []
            if a.unknown:
                u_data = json.loads(a.unknown.read_text(encoding='utf-8'))
                if isinstance(u_data, list):
                    u_items = u_data
                elif isinstance(u_data, dict) and 'unknown_items' in u_data:
                    u_items = u_data['unknown_items']
            facts = []
            if a.master:
                import csv
                with open(a.master, encoding='utf-8-sig') as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        if a.name and (row.get('姓名') == a.name or row.get('球员姓名') == a.name):
                            facts.append(row)
            stats_data = []
            if a.stats:
                st_obj = json.loads(a.stats.read_text(encoding='utf-8'))
                if isinstance(st_obj, list):
                    stats_data = st_obj
                elif isinstance(st_obj, dict):
                    stats_data = [st_obj]
            rv = ResearchView(
                subject_name=a.name,
                subject_player_uid=a.player_uid,
                canonical_facts=facts,
                statements=stmts,
                claims=clms,
                verification_items=v_items,
                unknown_items=u_items,
                stats=stats_data,
            )
            if a.format == 'markdown':
                md = rv.render_markdown()
                atomic(a.output, md.encode('utf-8'))
                result = {'output': str(a.output), 'format': 'markdown'}
            else:
                d = rv.to_dict()
                save(a.output, d)
                result = d
        elif a.command == 'stats-ingest':
            from .adapters.cba_stats import CBAStatsAdapter, decrypt_cba_envelope
            from .stats import validate_stats_record, deduplicate_and_reconcile_stats
            key_bytes = a.key.encode('utf-8') if a.key else None
            adapter = CBAStatsAdapter(key=key_bytes)
            registry = None
            if a.identity_registry:
                from .player_identity import load_registry
                registry = load_registry(a.identity_registry)

            records = []
            if a.offline_payload:
                raw_bytes = a.offline_payload.read_bytes()
                try:
                    payload_obj = json.loads(raw_bytes.decode('utf-8'))
                    if isinstance(payload_obj, str):
                        decoded_data, decoded_sha = decrypt_cba_envelope(raw_bytes, adapter.get_encryption_key())
                    elif isinstance(payload_obj, dict) and "records" in payload_obj:
                        decoded_data = payload_obj
                        decoded_sha = digest(raw_bytes)
                    else:
                        decoded_data = payload_obj
                        decoded_sha = digest(raw_bytes)
                except Exception:
                    decoded_data, decoded_sha = decrypt_cba_envelope(raw_bytes, adapter.get_encryption_key())

                prov_base = {
                    "url": f"offline://{a.offline_payload.name}",
                    "endpoint": "/api/player-base-list",
                    "raw_sha256": digest(raw_bytes),
                    "decoded_sha256": decoded_sha,
                    "season": str(a.season),
                    "match_type_id": str(a.match_type),
                }
                raw_list = decoded_data.get("records", []) if isinstance(decoded_data, dict) else decoded_data
                for r in raw_list:
                    rec = adapter.transform_provider_record(r, prov_base, registry=registry)
                    records.append(rec)
            else:
                resp = adapter.fetch_player_base_page(
                    season=a.season,
                    match_type_id=int(a.match_type),
                    page_number=1,
                    page_size=a.page_size,
                    team_id=a.team_id,
                )
                raw_list = resp["decoded_data"].get("records", [])
                prov_base = {
                    "url": resp["url"],
                    "endpoint": resp["endpoint"],
                    "raw_sha256": resp["raw_sha256"],
                    "decoded_sha256": resp["decoded_sha256"],
                    "season": str(a.season),
                    "match_type_id": str(a.match_type),
                    "captured_at": resp["captured_at"],
                    "request_payload": resp["request_payload"],
                }
                for r in raw_list:
                    rec = adapter.transform_provider_record(r, prov_base, registry=registry)
                    records.append(rec)

            records = deduplicate_and_reconcile_stats(records)
            save(a.output, records)
            result = {"count": len(records), "output": str(a.output)}

        elif a.command == 'stats-validate':
            from .stats import validate_stats_record
            data = json.loads(a.input.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                items = [data]
            elif isinstance(data, list):
                items = data
            else:
                raise ValueError("Expected dict or list in stats input")
            validated = [validate_stats_record(x) for x in items]
            result = {"validated_count": len(validated), "status": "VALID"}
            if a.output:
                save(a.output, result)
        elif a.command == 'ops-sync':
            from .operational_sync import run_operational_sync
            instance = private_instance()
            out_dir = a.output_dir if a.output_dir is not None else (instance.data_root / 'ops_sync')
            result = run_operational_sync(
                engine_root=root,
                instance=instance,
                bundles_dir=a.bundles_dir,
                output_dir=out_dir,
                registration_snapshots_dir=a.registration_snapshots_dir,
                published_status_path=a.published_status,
                consumer_manifest_path=a.consumer_manifest,
                player_fixtures_path=a.player_fixtures,
                identity_registry_path=a.identity_registry,
                approved_mentions_path=a.approved_mentions,
                max_external_citations_per_card=a.max_external_citations_per_card,
                dry_run=a.dry_run,
                game_logs_dir=a.game_logs_dir,
                coverage_ledger_path=a.coverage_ledger,
                negative_receipts_path=a.negative_receipts,
            )
        elif a.command == 'build-person-card':
            from .person_card_builder import (
                _load_game_logs_from_dir,
                _read_csv_rows,
                _read_json_or_jsonl,
                build_person_card,
            )
            configured = a.instance_root is not None or bool(os.environ.get('CBA_KB_INSTANCE_ROOT'))
            instance = private_instance() if configured else None
            master_rows = _read_csv_rows(a.master_csv) if a.master_csv is not None else None
            foreign_rows = _read_csv_rows(a.foreign_csv) if a.foreign_csv is not None else None
            id_reg = (
                json.loads(a.identity_registry.read_text(encoding='utf-8'))
                if a.identity_registry is not None
                else None
            )
            season_stats = _read_json_or_jsonl(a.season_stats) if a.season_stats is not None else None
            game_stats = _load_game_logs_from_dir(a.game_logs_dir) if a.game_logs_dir is not None else None
            doc_bundles = None
            if a.ops_checkpoint is not None and a.ops_checkpoint.is_file():
                ckpt_obj = json.loads(a.ops_checkpoint.read_text(encoding='utf-8'))
                raw_b = ckpt_obj.get('consumed_bundles') if isinstance(ckpt_obj, dict) else None
                if isinstance(raw_b, dict):
                    doc_bundles = [dict(v) for _, v in sorted(raw_b.items()) if isinstance(v, dict)]
                elif isinstance(raw_b, list):
                    doc_bundles = [dict(v) for v in raw_b if isinstance(v, dict)]
            neg_recs = (
                _read_json_or_jsonl(a.negative_receipts)
                if a.negative_receipts is not None
                else None
            )
            person_reg = (
                json.loads(a.person_registry.read_text(encoding='utf-8'))
                if a.person_registry is not None
                else None
            )
            bio_profiles = (
                json.loads(a.bio_profiles.read_text(encoding='utf-8'))
                if a.bio_profiles is not None
                else None
            )
            story_recs = (
                _read_json_or_jsonl(a.story_records)
                if a.story_records is not None
                else None
            )
            coach_facets = (
                _read_json_or_jsonl(a.coach_role_facets)
                if a.coach_role_facets is not None
                else None
            )
            role_tenures = (
                _read_json_or_jsonl(a.role_tenures)
                if a.role_tenures is not None
                else None
            )
            timeline_events = (
                _read_json_or_jsonl(a.timeline_events)
                if a.timeline_events is not None
                else None
            )
            result = build_person_card(
                a.person,
                season=a.season,
                recent_games_window=a.recent_games_window,
                instance=instance,
                master_rows=master_rows,
                foreign_rows=foreign_rows,
                identity_registry=id_reg,
                season_stats_records=season_stats,
                game_stats_records=game_stats,
                document_bundles=doc_bundles,
                negative_receipts=neg_recs,
                output_dir=a.output_dir,
                register_for_sync=a.register_for_sync,
                entity_role=a.entity_role,
                visibility=a.visibility,
                card_style=a.card_style,
                person_registry=person_reg,
                person_bio_profiles=bio_profiles,
                story_records=story_recs,
                coach_role_facets=coach_facets,
                role_tenures=role_tenures,
                timeline_events=timeline_events,
            )
            if a.format == 'markdown':
                stage(a.command, 'done')
                if result.get('markdown'):
                    print(result['markdown'], end='')
                else:
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                return
        elif a.command == 'export-person-cards':
            from .person_card_builder import (
                _load_game_logs_from_dir,
                _read_csv_rows,
                _read_json_or_jsonl,
                build_person_card,
            )
            configured = a.instance_root is not None or bool(os.environ.get('CBA_KB_INSTANCE_ROOT'))
            instance = private_instance() if configured else None
            master_rows = _read_csv_rows(a.master_csv) if a.master_csv is not None else None
            foreign_rows = _read_csv_rows(a.foreign_csv) if a.foreign_csv is not None else None
            id_reg = (
                json.loads(a.identity_registry.read_text(encoding='utf-8'))
                if a.identity_registry is not None
                else None
            )
            season_stats = _read_json_or_jsonl(a.season_stats) if a.season_stats is not None else None
            game_stats = _load_game_logs_from_dir(a.game_logs_dir) if a.game_logs_dir is not None else None
            doc_bundles = None
            if a.ops_checkpoint is not None and a.ops_checkpoint.is_file():
                ckpt_obj = json.loads(a.ops_checkpoint.read_text(encoding='utf-8'))
                raw_b = ckpt_obj.get('consumed_bundles') if isinstance(ckpt_obj, dict) else None
                if isinstance(raw_b, dict):
                    doc_bundles = [dict(v) for _, v in sorted(raw_b.items()) if isinstance(v, dict)]
                elif isinstance(raw_b, list):
                    doc_bundles = [dict(v) for v in raw_b if isinstance(v, dict)]
            neg_recs = (
                _read_json_or_jsonl(a.negative_receipts)
                if a.negative_receipts is not None
                else None
            )
            players = [p.strip() for p in a.players.split(',') if p.strip()]
            exported_cards = []
            exported_count = 0
            for player in players:
                card_res = build_person_card(
                    player,
                    season=a.season,
                    recent_games_window=a.recent_games_window,
                    instance=instance,
                    master_rows=master_rows,
                    foreign_rows=foreign_rows,
                    identity_registry=id_reg,
                    season_stats_records=season_stats,
                    game_stats_records=game_stats,
                    document_bundles=doc_bundles,
                    negative_receipts=neg_recs,
                    output_dir=a.output_dir,
                    game_stats_degraded=bool(a.game_stats_degraded),
                    entity_role=a.entity_role,
                    visibility=a.visibility,
                )
                if card_res.get('status') == 'BUILT':
                    exported_count += 1
                exported_cards.append({
                    'player': player,
                    'status': card_res.get('status'),
                    'visibility': a.visibility,
                    'filename': card_res.get('filename'),
                    'card_path': card_res.get('card_path'),
                    'card_sha256': card_res.get('card_sha256'),
                })
            result = {
                'season': a.season,
                'visibility': a.visibility,
                'output_dir': str(a.output_dir),
                'exported_count': exported_count,
                'cards': exported_cards,
            }
        elif a.command == 'snowball-query':
            import shlex
            from .cloud_state import R2CloudStateStore, R2Config
            from .drive import upsert_snowball_card_to_drive
            from .snowball_orchestrator import LocalCliAcquisitionBackend, SnowballOrchestrator
            store = R2CloudStateStore(R2Config.from_env())
            effective_instance_root = a.snowball_instance_root or a.instance_root
            configured = effective_instance_root is not None or bool(os.environ.get('CBA_KB_INSTANCE_ROOT'))
            lazy_dir = None
            ensure_local_instance_fn = None
            on_state_mutated_fn = None
            if a.lazy_pull_bundle:
                if effective_instance_root is not None:
                    lazy_dir = Path(effective_instance_root).expanduser().resolve()
                elif os.environ.get('CBA_KB_INSTANCE_ROOT'):
                    lazy_dir = Path(os.environ['CBA_KB_INSTANCE_ROOT']).expanduser().resolve()
                else:
                    lazy_dir = Path('./workspace/cloud_instance').resolve()
                bundle_key = a.bundle_key
                def _ensure_local_bundle() -> Path:
                    store.pull_instance_bundle(lazy_dir, key=bundle_key)
                    return lazy_dir
                def _push_mutated_bundle(_res: dict) -> None:
                    if lazy_dir.is_dir():
                        store.push_instance_bundle(lazy_dir, key=bundle_key)
                ensure_local_instance_fn = _ensure_local_bundle
                on_state_mutated_fn = _push_mutated_bundle
                instance = (
                    load_instance(root, lazy_dir)
                    if lazy_dir.is_dir() and (lazy_dir / 'config').is_dir()
                    else None
                )
            else:
                instance = load_instance(root, effective_instance_root) if configured else None
            collector_cmd = shlex.split(a.collector_cmd) if a.collector_cmd else None
            backend = LocalCliAcquisitionBackend(
                collector_cmd=collector_cmd,
                instance=instance,
                instance_root=lazy_dir if (a.lazy_pull_bundle and instance is None) else None,
            )
            snowball_folder_id = a.snowball_folder_id or os.environ.get('CBA_KB_DRIVE_SNOWBALL_FOLDER_ID')
            raw_forbidden = a.forbidden_folder_ids or os.environ.get('CBA_KB_DRIVE_PROTECTED_FOLDER_IDS') or ''
            forbidden_ids = [item.strip() for item in raw_forbidden.split(',') if item.strip()]
            drive_upserter = None
            production_policy = None
            if snowball_folder_id:
                if instance is not None:
                    try:
                        production_policy = instance.read_json('production.json')
                    except FileNotFoundError:
                        production_policy = None
                    drive = Drive(root, instance)
                    drive_upserter = lambda **kw: upsert_snowball_card_to_drive(drive, **kw)
                elif os.environ.get('CBA_KB_DRIVE_TOKEN_JSON'):
                    drive = Drive(root, None)
                    drive_upserter = lambda **kw: upsert_snowball_card_to_drive(drive, **kw)
            orch = SnowballOrchestrator(
                state_store=store,
                acquisition_backend=backend,
                drive_upserter=drive_upserter,
                snowball_folder_id=snowball_folder_id,
                forbidden_folder_ids=forbidden_ids,
                production_policy=production_policy,
                ensure_local_instance_fn=ensure_local_instance_fn,
                on_state_mutated_fn=on_state_mutated_fn,
            )
            explicit_job_id = a.job_id.strip() if isinstance(a.job_id, str) and a.job_id.strip() else None
            explicit_owner_id = a.owner_id.strip() if isinstance(a.owner_id, str) and a.owner_id.strip() else None
            result = orch.get_or_acquire_person(
                a.person,
                season=a.season,
                force_refresh=a.force_refresh,
                freshness_ttl_hours=a.freshness_ttl_hours,
                job_id=explicit_job_id,
                owner_id=explicit_owner_id,
            )
            if a.format == 'markdown':
                stage(a.command, 'done')
                if result.get('card_markdown'):
                    print(result['card_markdown'], end='')
                else:
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                return
        elif a.command == 'cloud-state-push':
            from .cloud_state import R2CloudStateStore, R2Config
            store = R2CloudStateStore(R2Config.from_env())
            if a.legacy_multifile:
                result = store.push_instance_snapshot(a.source_dir, prefix=a.prefix)
            else:
                result = store.push_instance_bundle(a.source_dir, key=a.bundle_key)
        elif a.command == 'cloud-state-pull':
            from .cloud_state import R2CloudStateStore, R2Config
            store = R2CloudStateStore(R2Config.from_env())
            if a.legacy_multifile:
                result = store.pull_instance_snapshot(a.output_dir, prefix=a.prefix)
            else:
                result = store.pull_instance_bundle(a.output_dir, key=a.bundle_key)
        elif a.command == 'compact-drive-archive':
            import csv
            from .archive_compactor import DEFAULT_PROTECTED_BUNDLE_RELEASES, compact_drive_archive
            configured = a.instance_root is not None or bool(os.environ.get('CBA_KB_INSTANCE_ROOT'))
            instance = load_instance(root, a.instance_root) if configured else None
            production_policy = None
            if instance is not None:
                try:
                    production_policy = instance.read_json('production.json')
                except FileNotFoundError:
                    production_policy = None
            history_folder_id = a.history_folder_id
            if not history_folder_id and isinstance(production_policy, dict):
                zones = production_policy.get('zones')
                if isinstance(zones, dict):
                    history_folder_id = zones.get('history')
            active_asset_ids = [item.strip() for item in (a.active_asset_ids or '').split(',') if item.strip()]
            protected_folder_ids = [item.strip() for item in (a.protected_folder_ids or '').split(',') if item.strip()]
            keep_release_dirs = (
                tuple(item.strip() for item in a.keep_release_dirs.split(',') if item.strip())
                if a.keep_release_dirs
                else DEFAULT_PROTECTED_BUNDLE_RELEASES
            )
            release_status = None
            if a.release_status_file is not None:
                release_status = json.loads(a.release_status_file.read_text(encoding='utf-8'))
            manifest_rows = None
            if a.manifest_file is not None:
                raw_manifest = a.manifest_file.read_text(encoding='utf-8')
                if a.manifest_file.suffix.lower() == '.json':
                    parsed_m = json.loads(raw_manifest)
                    manifest_rows = parsed_m if isinstance(parsed_m, list) else []
                else:
                    manifest_rows = list(csv.DictReader(raw_manifest.splitlines()))
            drive = Drive(root, instance)
            result = compact_drive_archive(
                drive,
                history_folder_id=history_folder_id or '',
                active_asset_ids=active_asset_ids,
                protected_folder_ids=protected_folder_ids,
                active_release_id=a.active_release_id,
                previous_release_id=a.previous_release_id,
                keep_release_dirs=keep_release_dirs,
                execute=bool(a.execute),
                tag=a.tag,
                release_status=release_status,
                release_status_file_id=a.release_status_file_id,
                manifest_rows=manifest_rows,
                production_policy=production_policy,
            )
        elif a.command == 'refresh-snowball-cards':
            from .drive import upsert_snowball_card_to_drive
            from .person_card_builder import build_person_card
            configured = a.instance_root is not None or bool(os.environ.get('CBA_KB_INSTANCE_ROOT'))
            instance = load_instance(root, a.instance_root) if configured else None
            players = [p.strip() for p in a.players.split(',') if p.strip()]
            snowball_folder_id = a.snowball_folder_id or os.environ.get('CBA_KB_DRIVE_SNOWBALL_FOLDER_ID')
            raw_forbidden = a.forbidden_folder_ids or os.environ.get('CBA_KB_DRIVE_PROTECTED_FOLDER_IDS') or ''
            forbidden_ids = [item.strip() for item in raw_forbidden.split(',') if item.strip()]
            production_policy = None
            drive = None
            if a.execute and snowball_folder_id:
                if instance is not None:
                    try:
                        production_policy = instance.read_json('production.json')
                    except FileNotFoundError:
                        production_policy = None
                    drive = Drive(root, instance)
                elif os.environ.get('CBA_KB_DRIVE_TOKEN_JSON'):
                    drive = Drive(root, None)
            processed = []
            built_count = 0
            upserted_count = 0
            for player in players:
                card_res = build_person_card(
                    player,
                    season=a.season,
                    instance=instance,
                    output_dir=a.output_dir,
                    game_stats_degraded=bool(a.game_stats_degraded),
                )
                entry = {
                    'player': player,
                    'status': card_res.get('status'),
                    'filename': card_res.get('filename'),
                }
                if card_res.get('status') == 'BUILT' and card_res.get('markdown'):
                    built_count += 1
                    if a.execute and drive is not None and snowball_folder_id:
                        receipt = upsert_snowball_card_to_drive(
                            drive,
                            folder_id=snowball_folder_id,
                            filename=card_res['filename'],
                            content_bytes=str(card_res['markdown']).encode('utf-8'),
                            forbidden_folder_ids=forbidden_ids,
                            production_policy=production_policy,
                            player_name=player,
                            season=a.season,
                        )
                        entry['drive_sync'] = receipt
                        upserted_count += 1
                processed.append(entry)
            cleanup_plan = None
            if getattr(a, 'clean_duplicates', False) and snowball_folder_id:
                from .drive import plan_and_clean_snowball_duplicates
                if drive is None:
                    if instance is not None:
                        drive = Drive(root, instance)
                    elif os.environ.get('CBA_KB_DRIVE_TOKEN_JSON'):
                        drive = Drive(root, None)
                if drive is not None:
                    canonical_map = {
                        str(e.get('person_uid') or ''): str(e.get('filename') or '')
                        for e in processed
                        if e.get('person_uid') and e.get('filename')
                    }
                    registry_persons: list[dict] = []
                    if instance is not None:
                        for reg_cand in (
                            instance.root / 'staging' / 'person_registry.json',
                            instance.data_root / 'staging' / 'person_registry.json',
                            instance.data_root / 'person_registry.json',
                        ):
                            if reg_cand.is_file():
                                try:
                                    reg_doc = json.loads(reg_cand.read_text(encoding='utf-8'))
                                    raw_plist = reg_doc.get('persons') if isinstance(reg_doc, dict) else reg_doc
                                    if isinstance(raw_plist, list):
                                        registry_persons = [r for r in raw_plist if isinstance(r, dict)]
                                        break
                                except (OSError, ValueError):
                                    pass
                    cleanup_plan = plan_and_clean_snowball_duplicates(
                        drive,
                        folder_id=snowball_folder_id,
                        persons=registry_persons,
                        canonical_filenames_by_uid=canonical_map,
                        forbidden_folder_ids=forbidden_ids,
                        production_policy=production_policy,
                        execute=bool(a.execute),
                    )
            result = {
                'mode': 'execute' if a.execute else 'plan_only',
                'season': a.season,
                'built_count': built_count,
                'upserted_count': upserted_count,
                'processed': processed,
                'cleanup_plan': cleanup_plan,
            }
        elif a.command == 'build-club-card':
            from .club_card_builder import build_club_panorama_card
            from .person_card_builder import _read_csv_rows, _read_json_or_jsonl
            seasons = tuple(s.strip() for s in a.seasons.split(',') if s.strip())
            org_profile = None
            if a.organization_profiles is not None:
                raw_orgs = json.loads(a.organization_profiles.read_text(encoding='utf-8'))
                if isinstance(raw_orgs, dict):
                    if isinstance(raw_orgs.get('organizations'), list):
                        org_list = raw_orgs['organizations']
                    else:
                        org_list = [raw_orgs]
                elif isinstance(raw_orgs, list):
                    org_list = raw_orgs
                else:
                    raise ValueError('ORGANIZATION_PROFILES_INVALID')
                query_cf = a.club.strip().casefold()
                for cand in org_list:
                    if not isinstance(cand, dict):
                        continue
                    names = [
                        cand.get('organization_id'),
                        cand.get('canonical_name'),
                        cand.get('short_name'),
                        *(cand.get('aliases') or ()),
                    ]
                    if any(isinstance(n, str) and n.strip().casefold() == query_cf for n in names):
                        org_profile = cand
                        break
            master_rows = _read_csv_rows(a.master_csv) if a.master_csv is not None else None
            foreign_rows = _read_csv_rows(a.foreign_csv) if a.foreign_csv is not None else None
            staff_snaps = _read_json_or_jsonl(a.staff_snapshots) if a.staff_snapshots is not None else None
            coach_facets = _read_json_or_jsonl(a.coach_role_facets) if a.coach_role_facets is not None else None
            story_recs = _read_json_or_jsonl(a.story_records) if a.story_records is not None else None
            roster_ledger = _read_json_or_jsonl(a.roster_ledger) if a.roster_ledger is not None else None
            person_reg = (
                json.loads(a.person_registry.read_text(encoding='utf-8'))
                if a.person_registry is not None
                else None
            )
            result = build_club_panorama_card(
                a.club,
                seasons=seasons,
                organization_profile=org_profile,
                master_rows=master_rows,
                foreign_rows=foreign_rows,
                staff_snapshots=staff_snaps,
                coach_role_facets=coach_facets,
                story_records=story_recs,
                roster_ledger=roster_ledger,
                visibility=a.visibility,
                card_style=a.card_style,
                person_registry=person_reg,
                output_dir=a.output_dir,
                observed_until=a.observed_until,
            )
            if a.format == 'markdown':
                stage(a.command, 'done')
                if result.get('markdown'):
                    print(result['markdown'], end='')
                else:
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                return
        elif a.command == 'build-public-site':
            from .person_card_builder import _read_json_or_jsonl
            from .static_site_builder import build_public_site
            if not a.club_card.is_file():
                raise ValueError(f'CLUB_CARD_NOT_FOUND:{a.club_card}')
            if not a.person_cards_dir.is_dir():
                raise ValueError(f'PERSON_CARDS_DIR_NOT_FOUND:{a.person_cards_dir}')
            club_card = json.loads(a.club_card.read_text(encoding='utf-8'))
            person_cards = []
            for p_file in sorted(a.person_cards_dir.glob('*.json')):
                loaded = json.loads(p_file.read_text(encoding='utf-8'))
                if isinstance(loaded, dict):
                    person_cards.append(loaded)
                elif isinstance(loaded, list):
                    person_cards.extend(item for item in loaded if isinstance(item, dict))
            story_recs = (
                _read_json_or_jsonl(a.story_records)
                if a.story_records is not None
                else None
            )
            result = build_public_site(
                club_card=club_card,
                person_cards=person_cards,
                output_dir=a.output_dir,
                site_title=a.site_title,
                observed_until=a.observed_until,
                base_url=a.base_url,
                story_records=story_recs,
            )
        elif a.command == 'compose-verified-brief':
            from .editorial_brief import compose_verified_brief
            from .person_card_builder import _read_json_or_jsonl
            if not a.facts.is_file():
                raise ValueError(f'FACTS_FILE_NOT_FOUND:{a.facts}')
            raw_text = a.facts.read_text(encoding='utf-8').strip()
            try:
                parsed_facts = json.loads(raw_text)
                if isinstance(parsed_facts, dict) and isinstance(parsed_facts.get('facts'), list):
                    facts = parsed_facts['facts']
                elif isinstance(parsed_facts, list):
                    facts = parsed_facts
                elif isinstance(parsed_facts, dict):
                    facts = [parsed_facts]
                else:
                    raise ValueError('FACTS_INPUT_INVALID')
            except json.JSONDecodeError:
                facts = _read_json_or_jsonl(a.facts)
            result = compose_verified_brief(
                facts,
                entity_name=a.entity,
                max_chars=a.max_chars,
                visibility=a.visibility,
            )
            if a.output is not None:
                save(a.output, result)
        elif a.command == 'draft-wiki-candidates':
            from .wiki_draft_extractor import extract_wiki_candidates
            candidate_records = None
            if getattr(a, 'candidates_file', None) is not None:
                candidate_records = json.loads(a.candidates_file.read_text(encoding='utf-8'))
            result = extract_wiki_candidates(
                sources_dir=a.sources_dir,
                person_registry=a.person_registry,
                output_path=a.output,
                verify_anchors=bool(getattr(a, 'verify_anchors', True)),
                evidence_dir=getattr(a, 'evidence_dir', None),
                candidate_records=candidate_records,
            )
        elif a.command == 'social-workbench':
            from .social_workbench import (
                apply_social_workbench_csv,
                export_social_workbench_csv,
                ingest_social_feed_batch,
                merge_social_candidates_into_workbench,
            )
            if a.action == 'export':
                if a.person_registry is None:
                    raise ValueError('--person-registry is required for export')
                reg = json.loads(a.person_registry.read_text(encoding='utf-8'))
                result = export_social_workbench_csv(reg, a.output, reference_year=a.reference_year)
            elif a.action == 'merge-candidates':
                wb = a.workbench or a.csv
                if wb is None or a.candidates is None or a.person_registry is None:
                    raise ValueError('--workbench, --candidates, and --person-registry are required for merge-candidates')
                result = merge_social_candidates_into_workbench(
                    wb,
                    a.candidates,
                    a.person_registry,
                    output_path=a.output,
                    reference_year=a.reference_year,
                )
            elif a.action == 'ingest-feeds':
                if a.feeds_dir is None:
                    raise ValueError('--feeds-dir is required for ingest-feeds')
                result = ingest_social_feed_batch(
                    a.feeds_dir,
                    output_posts_path=a.output,
                    profiles_path=a.profiles,
                    reject_synthetic_stubs=bool(a.strict_production),
                )
            else:
                wb = a.csv or a.workbench
                if wb is None:
                    raise ValueError('--csv is required for apply')
                result = apply_social_workbench_csv(
                    wb,
                    output_path=a.output,
                    reject_synthetic_stubs=bool(a.strict_production),
                )
        elif a.command == 'social-bind':
            from .social_workbench import bind_social_account
            result = bind_social_account(
                person_uid=a.person_uid,
                canonical_name=a.canonical_name,
                platform=a.platform,
                account_handle_or_id=a.handle,
                raw_input_or_share_text=a.raw_input,
                operator_type=a.operator_type,
                account_status=a.account_status,
                club=a.club,
                content_focus_summary=a.focus,
            )
        elif a.command == 'run-milestone-parity-eval':
            from .mcp_domains.alltime_rank_and_calibration import evaluate_milestone_parity_suite
            res = evaluate_milestone_parity_suite(calibration_ledger_path=a.calibration_ledger)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get('passed') else 1
        elif a.command == 'b5-eval':
            from .b5_blind_eval import run_b5_eval_from_files
            min_q = a.min_questions if a.min_questions is not None else (50 if a.strict_production else 1)
            result = run_b5_eval_from_files(
                a.questions,
                a.responses,
                mode=a.mode,
                strict_production=bool(a.strict_production),
                min_questions=min_q,
            )
            if a.output is not None:
                a.output.parent.mkdir(parents=True, exist_ok=True)
                a.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        elif a.command == 'cloud-shards-push':
            from .cloud_state import R2CloudStateStore, R2Config
            store = R2CloudStateStore(R2Config.from_env())
            result = store.push_sharded_bundle(
                a.source_dir,
                prefix=a.prefix,
                reject_synthetic_stubs=not bool(a.allow_synthetic_stubs),
                incremental=not bool(a.no_incremental),
            )
        elif a.command == 'cloud-shards-pull':
            from .cloud_state import R2CloudStateStore, R2Config
            store = R2CloudStateStore(R2Config.from_env())
            clubs_list = [c.strip() for c in str(a.clubs or '').split(',') if c.strip()] or None
            result = store.pull_sharded_bundle(
                a.local_dir,
                prefix=a.prefix,
                clubs=clubs_list,
                incremental=not bool(a.no_incremental),
            )
        elif a.command in ("identity-link", "identity-unmerge"):
            from .identity_links import mutate_identity

            result = mutate_identity(
                a.instance_dir, a.operator_acl, link_file=getattr(a, "link_file", None),
                link_id=getattr(a, "link_id", None), reason=getattr(a, "reason", None),
                require_pinned_acl=a.instance_root is not None,
            )
        elif a.command == 'assemble-history-seed':
            from .canonical_projection import assemble_history_seed
            result = assemble_history_seed(a.source, a.output)
        elif a.command == 'export-scored-identity-candidates':
            from .identity_candidate_scorer import export_scored_identity_candidates_file
            clubs_arg = [c.strip() for c in str(getattr(a, 'clubs', '') or '').split(',') if c.strip()] or None
            result = export_scored_identity_candidates_file(
                a.input_dir,
                a.output,
                min_score=float(getattr(a, 'min_score', 0.25)),
                include_retired_clusters=bool(getattr(a, 'include_retired_clusters', False)),
                clubs=clubs_arg,
                history_dirs=getattr(a, 'history_dir', ()) or (),
            )
        elif a.command == 'refresh-instance-shards':
            from .instance_refresh import refresh_instance_shards
            result = refresh_instance_shards(
                a.instance_dir,
                a.output_dir,
                history_dirs=a.history_dir,
                reject_synthetic_stubs=not bool(a.allow_synthetic_stubs),
                build_single_bundle=not bool(a.no_single_bundle),
                reference_year=a.reference_year,
                enforce_production_floors=bool(getattr(a, 'production_floors', False)),
                previous_output_dir=getattr(a, 'previous_output_dir', None),
                skip_if_unchanged_batch=bool(getattr(a, 'skip_if_unchanged_batch', True)),
                force_rebuild=bool(getattr(a, 'force_rebuild', False)),
                profile_config=getattr(a, 'profile_config', None),
                history_snapshot_dir=getattr(a, 'history_snapshot_dir', None),
                cbanet_snapshot_dir=getattr(a, 'cbanet_snapshot_dir', None),
                fiba_snapshot_dir=getattr(a, 'fiba_snapshot_dir', None),
                tactical_snapshot_dir=getattr(a, 'tactical_snapshot_dir', None),
                **({"attestation_key_file": a.attestation_key_file} if getattr(a, "attestation_key_file", None) is not None else {}),
            )
        elif a.command == 'prune-instance-runtime':
            from .runtime_gc import prune_instance_runtime
            result = prune_instance_runtime(
                a.runtime_dir,
                keep_generations=a.keep_generations,
                keep_backups=a.keep_backups,
                apply=bool(a.apply),
                include_legacy_collector_dirs=bool(a.include_legacy_collector_dirs),
                protect_dirs=getattr(a, 'protect_dir', ()),
            )
        elif a.command == 'mcp-serve':
            if a.legacy_snowball or (a.data_dir is None and a.bundle_tarball is None and a.shard_dir is None and a.r2_shard_prefix is None):
                from .cloud_state import R2CloudStateStore, R2Config
                from .mcp_server import SnowballMCPServer
                from .snowball_orchestrator import SnowballOrchestrator
                store = R2CloudStateStore(R2Config.from_env())
                orch = SnowballOrchestrator(state_store=store)
                SnowballMCPServer(orch).serve_stdio()
                stage(a.command, 'done')
                return
            from .club_sharding import ShardedHotReloadManager
            from .mcp_auth import MCPAuditLogger, load_mcp_acl
            from .mcp_http import serve_streamable_http
            from .mcp_server import TieredKnowledgeMCPServer
            from .mcp_tools import KnowledgeDataset
            reload_mgr = None
            if a.r2_shard_prefix is not None:
                from .cloud_state import R2CloudStateStore, R2Config
                clubs_list = [c.strip() for c in str(a.clubs or '').split(',') if c.strip()] or None
                store = R2CloudStateStore(R2Config.from_env())
                reload_mgr = ShardedHotReloadManager(
                    r2_store=store,
                    r2_shard_prefix=a.r2_shard_prefix,
                    clubs=clubs_list,
                    demand_ledger_path=a.demand_ledger,
                    reload_ttl_seconds=a.reload_ttl_seconds,
                    background_poll=bool(a.background_poll),
                )
                dataset = reload_mgr.initial_load()
            elif a.shard_dir is not None:
                clubs_list = [c.strip() for c in str(a.clubs or '').split(',') if c.strip()] or None
                reload_mgr = ShardedHotReloadManager(
                    shard_dir=a.shard_dir,
                    clubs=clubs_list,
                    demand_ledger_path=a.demand_ledger,
                    reload_ttl_seconds=a.reload_ttl_seconds,
                    background_poll=bool(a.background_poll),
                )
                dataset = reload_mgr.initial_load()
            elif a.bundle_tarball is not None:
                dataset = KnowledgeDataset.from_bundle_tarball(
                    a.bundle_tarball, demand_ledger_path=a.demand_ledger
                )
            else:
                dataset = KnowledgeDataset.from_data_dir(
                    a.data_dir, demand_ledger_path=a.demand_ledger
                )
            acl = load_mcp_acl(acl_path=a.acl)
            audit_logger = MCPAuditLogger(audit_log_path=a.audit_log) if a.audit_log is not None else None
            server = TieredKnowledgeMCPServer(dataset, acl=acl, audit_logger=audit_logger, reload_manager=reload_mgr)
            admin_cred = os.environ.get(a.admin_credential_env, '') if a.admin_credential_env else ''
            if reload_mgr is not None and a.background_poll:
                reload_mgr.start_background_poll(server)
            if a.transport == 'streamable-http':
                try:
                    serve_streamable_http(
                        server,
                        acl,
                        host=a.host,
                        port=a.port,
                        path=a.path,
                        reload_manager=reload_mgr,
                        admin_credential=admin_cred or None,
                    )
                finally:
                    if reload_mgr is not None:
                        reload_mgr.stop_background_poll()
            else:
                server.serve_stdio()
            stage(a.command, 'done')
            return
        elif a.command=='plan':
            from .current_state import clean
            def read_plan_input(path):
                data=path.read_bytes()
                clean(data,str(path))
                return json.loads(data)
            entries=read_plan_input(a.entries)
            dependencies=read_plan_input(a.dependencies) if a.dependencies else []
            closure=read_plan_input(a.closure) if a.closure else None
            if a.release_id.startswith('v1.5.4') and closure is None:
                raise ValueError('CANONICAL_CLOSURE_REQUIRED')
            if a.closure and not isinstance(closure,dict):
                raise ValueError('CLOSURE_CONTRACT_REQUIRED')
            if not isinstance(entries,list) or not entries or not all(isinstance(entry,dict) for entry in entries):
                raise ValueError('Release entries must be a nonempty list of objects')
            for entry in entries:
                clean(Path(entry['path']).read_bytes(),entry['name'])
            instance=private_instance();drive=Drive(root,instance)
            from .gates import authorize_plan
            request={'entries':entries,'status_id':a.status_id,'archive_id':a.archive_id,'dependencies':dependencies}
            authorize_plan(drive,root,request,a.environment,instance)
            result=prepare(
                drive,
                root/'workspace/outbox'/a.release_id,
                a.release_id,
                entries,
                a.archive_id,
                a.status_id,
                dependencies,
                carry_forward_artifacts=a.carry_forward_artifacts,
                closure=closure,
                environment=a.environment,
            )
        else:
            instance=private_instance();drive=Drive(root,instance)
            plan=read(a.release/'plan.json')
            from .gates import authorize_plan
            authorize_plan(drive,root,plan,plan.get('environment','sandbox'),instance)
            if a.command=='adopt-authority':
                result=adopt_execution_authority(
                    drive,a.release,
                    {'file_id':a.execution_authority_id,'sha256':a.execution_authority_sha256},
                    single_writer=a.single_writer,
                    reason=a.reason,
                )
            else:
                fn={'publish':publish,'verify':verify,'restore':restore}[a.command]
                kwargs={'single_writer':a.single_writer} if a.command!='verify' else {}
                if a.command in {'publish','verify'}:
                    values=(a.execution_authority_id,a.execution_authority_sha256)
                    if any(values) and not all(values):
                        raise ValueError('EXECUTION_AUTHORITY_ID_AND_SHA_REQUIRED')
                    if all(values):
                        kwargs['execution_authority']={
                            'file_id':a.execution_authority_id,
                            'sha256':a.execution_authority_sha256,
                        }
                result=fn(drive,a.release,**kwargs)
        stage(a.command,'done')
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0
    except Exception as exc:
        # OAuth/HTTP errors may contain sensitive parameters: never log raw transport errors.
        if isinstance(exc,(ValueError,RuntimeError)):
            message = str(exc)
            if a.command == 'refresh-instance-shards':
                from .instance_refresh import public_refresh_error
                message = public_refresh_error(message)
            p.exit(1, message + '\n')
        p.exit(1,f'{type(exc).__name__}: operation failed; check credentials/network and retry.\n')


if __name__=='__main__': main()
