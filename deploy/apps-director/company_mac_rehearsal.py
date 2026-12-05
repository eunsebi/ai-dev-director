"""One-shot rehearsal against a separate mailbox and a fixed Xcode fixture."""

import argparse
import json
import os
import plistlib
import subprocess
import time
from pathlib import Path
from datetime import datetime

from core.apps_mac_exchange import MAX_MESSAGE, publish, read_json
from core.apps_mac_runner import TrialRunner
from core.company_mac_jobs import CAPTURE, publish as publish_company

from . import mac_test

CASE = 'company-nas-proof-task_d11764e99a99'
REMOTE_MAILBOX = (
    'cd "$HOME/' + CASE + '/director" && SSH_ORIGINAL_COMMAND=mac-mailbox-v1 '
    'python3 -B -m deploy.apps-director.mac_test mailbox "../mailbox"'
)


def owner_settings():
    agent = Path.home() / 'Library/LaunchAgents/local.apps-director.mac-test.plist'
    with agent.open('rb') as stream:
        args = plistlib.load(stream)['ProgramArguments']
    active = read_json(Path(args[-1]))
    return mac_test.approval_settings(active)


def transport(message):
    result = subprocess.run(['/usr/bin/ssh', '-oBatchMode=yes', '-oStrictHostKeyChecking=yes',
                             'truenas', REMOTE_MAILBOX], input=json.dumps(message).encode(),
                            capture_output=True, timeout=40, check=True)
    if len(result.stdout) > MAX_MESSAGE:
        raise ValueError('rehearsal mailbox response too large')
    return json.loads(result.stdout)


def mac_tick(root):
    agent = Path.home() / 'Library/LaunchAgents/local.apps-director.mac-test.plist'
    with agent.open('rb') as stream:
        active = read_json(Path(plistlib.load(stream)['ProgramArguments'][-1]))
    config = {key: active[key] for key in
              ('approval_settings_plist', 'approval_origin', 'approval_token_file') if key in active}
    config.update(state=str(root / 'mac-state'), apps={
        CAPTURE: {'capture_helper': str(root / 'company-window-capture'),
                  'bundle_id': 'com.apple.TextEdit', 'window_title': 'PaperCode Mac Proof'},
        'mac-approval-trial': {'command': ['/usr/bin/xcrun', 'swift', 'test', '--jobs', '1'],
                               'source': ['Package.swift', 'Sources/*', 'Tests/*'],
                               'trusted_pass_line': 'Test Suite \'All tests\' passed'},
    })
    mac_test.tick(config, mailbox_transport=transport)


def register(root, mission):
    origin = (root / 'approval-origin').read_text().strip()
    client = TrialRunner(origin, (root / 'request-token').read_text().strip(), root / 'request-ledger.db')
    item = publish_company(root / 'mailbox', root / f'{mission}.json', client, CAPTURE, mission, b'')
    print(mission, item['request'])


def stage_xcode(root):
    item = publish(root / 'mailbox', 'mac-approval-trial', 'baseline', root / 'swift-fixture',
                   ['Package.swift', 'Sources/*', 'Tests/*'], root / 'xcode.json')
    print('Xcode', item['request'])


def results(root):
    for state in (*sorted(root.glob('C-*.json')), root / 'xcode.json'):
        if not state.exists():
            continue
        item = read_json(state)
        result = root / 'mailbox' / item['request'] / 'result.json'
        if result.exists():
            evidence = read_json(result)
            print(state.stem, evidence['status'], evidence['passed'], evidence['failed'],
                  'artifact' if evidence.get('artifact') else 'no-artifact')
        else:
            print(state.stem, 'waiting', item['expiresAt'])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['mac-tick', 'register', 'stage-xcode', 'results'])
    parser.add_argument('root', type=Path)
    parser.add_argument('--mission', choices=['C-905', 'C-906'])
    parser.add_argument('--watch', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    if args.action == 'register':
        if args.mission is None:
            parser.error('register requires a rehearsal mission')
        register(args.root, args.mission)
    elif args.action == 'mac-tick' and args.watch:
        expires = time.monotonic() + 20 * 60
        while time.monotonic() < expires:
            mac_tick(args.root)
            time.sleep(5)
    else:
        {'mac-tick': mac_tick, 'stage-xcode': stage_xcode, 'results': results}[args.action](args.root)


if __name__ == '__main__':
    main()
