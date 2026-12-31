"""Regression checks for the local ChatGPT-authenticated model transport."""
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from agents import Model
from codex_provider import (ModelOutputError, ModelSettingsError, check_codex_ready,
                            command, response_error, run_codex)
from diagnostics import ConnectionProbe


class CodexProviderTests(unittest.TestCase):
    def test_transient_rate_limit_waits_once_within_call_budget(self):
        waits = []
        calls = []
        def fake(args, **kwargs):
            if args[1:] == ['login', 'status']:
                return subprocess.CompletedProcess(args, 0, 'Logged in using ChatGPT', '')
            calls.append(kwargs['timeout'])
            if len(calls) == 1:
                return subprocess.CompletedProcess(args, 1, '', 'rate limit; Retry-After: 75')
            Path(args[args.index('--output-last-message') + 1]).write_text('{"ok":true}')
            return subprocess.CompletedProcess(args, 0, '', '')
        diagnostic = {}
        with patch('codex_provider.command', return_value=['/mock/codex']), \
                patch('codex_provider.subprocess.run', side_effect=fake):
            answer = run_codex('default', 'instructions', '{}', {}, 900, diagnostic,
                               sleep=waits.append)
        self.assertEqual(answer, '{"ok":true}')
        self.assertEqual(waits, [75.0])
        self.assertEqual(len(calls), 2)
        self.assertEqual(diagnostic['rate_limit_retries'], 1)
        self.assertEqual(diagnostic['limit_kind'], 'rate_limit')

    def test_hard_usage_limit_is_not_retried(self):
        self.assertEqual(response_error('rate limit exceeded').code, 'CODEX_RATE_LIMIT')
        self.assertEqual(response_error('usage limit reached').code, 'CODEX_USAGE_LIMIT')
        calls = []
        def fake(args, **kwargs):
            if args[1:] == ['login', 'status']:
                return subprocess.CompletedProcess(args, 0, 'Logged in using ChatGPT', '')
            calls.append(args)
            return subprocess.CompletedProcess(args, 1, '', 'usage limit reached')
        with patch('codex_provider.command', return_value=['/mock/codex']), \
                patch('codex_provider.subprocess.run', side_effect=fake):
            with self.assertRaises(ModelOutputError) as raised:
                run_codex('default', 'instructions', '{}', {}, 900, {},
                          sleep=lambda _wait: self.fail('hard quota must not sleep'))
        self.assertEqual(raised.exception.code, 'CODEX_USAGE_LIMIT')
        self.assertEqual(len(calls), 1)

    def test_rate_limit_wait_does_not_exceed_call_timeout(self):
        calls = []
        def fake(args, **kwargs):
            if args[1:] == ['login', 'status']:
                return subprocess.CompletedProcess(args, 0, 'Logged in using ChatGPT', '')
            calls.append(args)
            return subprocess.CompletedProcess(args, 1, '', 'rate limit; Retry-After: 120')
        diagnostic = {}
        with patch('codex_provider.command', return_value=['/mock/codex']), \
                patch('codex_provider.subprocess.run', side_effect=fake):
            with self.assertRaises(ModelOutputError) as raised:
                run_codex('default', 'instructions', '{}', {}, 90, diagnostic,
                          sleep=lambda _wait: self.fail('retry would exceed the timeout'))
        self.assertEqual(raised.exception.code, 'CODEX_USAGE_LIMIT')
        self.assertEqual(diagnostic['rate_limit_retries'], 0)
        self.assertEqual(len(calls), 1)

    def call(self):
        model = Model(backend='codex', model='default')
        reply = model._generate('구조를 확인한다.', {'evidence_id': 'PROBE'}, ConnectionProbe, 'probe')
        return model, reply

    def test_mac_finds_homebrew_codex_when_path_is_missing_it(self):
        homebrew = '/opt/homebrew/bin/codex'
        with patch.dict(os.environ, {'EQUITY_CODEX_EXECUTABLE': '', 'PATH': '/usr/bin:/bin'}), \
             patch('codex_provider.sys.platform', 'darwin'), \
             patch('codex_provider.shutil.which', side_effect=lambda path: homebrew if path == homebrew else None), \
             patch('codex_provider.subprocess.run', return_value=subprocess.CompletedProcess(
                 [], 0, 'Logged in using ChatGPT', '')) as worker:
            check_codex_ready()
        self.assertEqual(worker.call_args.args[0], [homebrew, 'login', 'status'])
        self.assertEqual(worker.call_args.kwargs['env']['PATH'].split(os.pathsep)[0], '/opt/homebrew/bin')

    def test_invalid_explicit_path_fails_without_using_another_cli(self):
        with patch.dict(os.environ, {'EQUITY_CODEX_EXECUTABLE': '/missing/codex'}), \
             patch('codex_provider.shutil.which', return_value=None) as find:
            with self.assertRaisesRegex(ModelSettingsError, 'EQUITY_CODEX_EXECUTABLE'):
                command()
        find.assert_called_once_with('/missing/codex')

    def test_chatgpt_login_and_isolated_schema_exec(self):
        def fake(args, **kwargs):
            self.assertNotIn('OPENAI_API_KEY', kwargs['env'])
            self.assertNotIn('OPENAI_BASE_URL', kwargs['env'])
            self.assertNotIn('DART_API_KEY', kwargs['env'])
            self.assertNotIn('CODEX_API_KEY', kwargs['env'])
            if args[1:] == ['login', 'status']:
                return subprocess.CompletedProcess(args, 0, '', 'Logged in using ChatGPT')
            for arg in ('--ignore-user-config','--skip-git-repo-check','--sandbox','read-only','--ephemeral'):
                self.assertIn(arg, args)
            self.assertIn('model_provider="openai"', args)
            self.assertIn('features.shell_tool=false', args)
            self.assertNotIn('--model', args)
            self.assertEqual(args[-1], '-')
            self.assertIn('"evidence_id": "PROBE"', kwargs['input'])
            self.assertNotIn('PROBE', args)
            layout = Path(args[args.index('--output-schema')+1])
            schema = json.loads(layout.read_text())
            self.assertFalse(schema['additionalProperties'])
            answer = Path(args[args.index('--output-last-message')+1])
            self.assertEqual(answer.parent,kwargs['cwd'])
            answer.write_text('{"evidence_id":"PROBE","message":"연결 확인"}')
            usage = json.dumps({'type':'turn.completed','usage':{'input_tokens':93,'output_tokens':12}})
            return subprocess.CompletedProcess(args, 0, usage, '')
        with patch('codex_provider.command', return_value=['/mock/codex']), \
             patch('codex_provider.subprocess.run', side_effect=fake) as worker, \
             patch.dict(os.environ,dict(OPENAI_API_KEY='secret',CODEX_API_KEY='secret',
                                       OPENAI_BASE_URL='mock-url',DART_API_KEY='secret')):
            model, reply = self.call()
        self.assertEqual(reply.message, '연결 확인')
        self.assertEqual(worker.call_count, 2)
        self.assertEqual(model.telemetry[-1]['input_tokens'],93)

    def test_valid_issuer_insight_survives_other_candidates_with_bad_citations(self):
        model = Model(backend='codex', model='default')
        observations = [{'observation_id':f'O{i}', 'evidence_id':f'E{i}', 'text':f'관측 {i}'}
                        for i in range(4)]
        candidate = dict(topic='growth',title='성장',kind='inference',observation_ids=['O0'],
                         interpretation='가능성',mechanism='가정',horizon='중기',countercase='다른 경우',
                         monitor='다음 공시',impact='uncertain',counter_observation_id='')
        output = {'insights':[
            {**candidate, 'observation_ids':['O0','O1','O2','O3']},
            {**candidate, 'observation_ids':['UNKNOWN']},
            candidate,
        ]}
        with patch('codex_provider.run_codex',return_value=json.dumps(output)):
            reply = model._cloud_research({},observations)
        self.assertEqual([i.evidence_ids for i in reply.insights],[['E0']])
        self.assertEqual([i['index'] for i in model.telemetry[-1]['rejected_model_items']],[0,1])
        self.assertEqual(model.telemetry[-1]['status'],'validated')

    def test_api_key_login_is_rejected_before_inference(self):
        with patch('codex_provider.command',return_value=['/mock/codex']), \
             patch('codex_provider.subprocess.run',return_value=subprocess.CompletedProcess(
                 [],0,'','Logged in using an API key')) as worker:
            with self.assertRaises(ModelOutputError) as err:
                self.call()
        self.assertEqual(err.exception.code,'CODEX_CHATGPT_LOGIN_REQUIRED')
        self.assertEqual(worker.call_count,1)

    def test_ollama_error_is_distinct(self):
        with patch('codex_provider.command',return_value=['/mock/codex']), \
             patch('codex_provider.subprocess.run',side_effect=[
                 subprocess.CompletedProcess([],0,'Logged in using ChatGPT',''),
                 subprocess.CompletedProcess([],1,'','usage credits: https://ollama.com/plans')]):
            with self.assertRaises(ModelOutputError) as err:
                self.call()
        self.assertEqual(err.exception.code,'CODEX_OLLAMA_ROUTE')


if __name__ == '__main__':
    unittest.main()
