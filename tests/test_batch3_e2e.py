"""Local HTTP contract checks using the real router, guard and bridge."""
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from scripts import openai_proxy, router, aihub_mcp, eval_bench, squad

class ContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calls = []
        self.upstream_status = 200
        owner = self
        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_POST(self):
                owner.calls.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                data = json.dumps({'choices': [{'message': {'content': 'green'}}], 'usage': {'prompt_tokens': 7, 'completion_tokens': 2}}).encode()
                self.send_response(owner.upstream_status)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(data)
        self.up = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        self.addCleanup(self.up.server_close)
        self.addCleanup(self.up.shutdown)
        self.env = patch.dict(os.environ, {'XAI_BASE_URL': f'http://127.0.0.1:{self.up.server_port}/v1', 'XAI_API_KEY': 'synthetic-test', 'AIHUB_PROXY_API_KEY': 'local-test', 'AIHUB_PROXY_ALLOWED_ORIGINS': ''})
        self.env.start()
        self.addCleanup(self.env.stop)
        router.reset_shared_guards()
        self.proxy = openai_proxy.create_server('127.0.0.1', 0, state_dir=Path(self.tmp.name))
        threading.Thread(target=self.proxy.serve_forever, daemon=True).start()
        self.addCleanup(self.proxy.server_close)
        self.addCleanup(self.proxy.shutdown)
    def post(self, text='hello', token='local-test', origin=None):
        headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer '+token}
        if origin: headers['Origin'] = origin
        req = urllib.request.Request(f'http://127.0.0.1:{self.proxy.server_port}/v1/chat/completions', data=json.dumps({'model':'xai/grok-3-mini','messages':[{'role':'user','content':text}]}).encode(), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r: return r.status, json.load(r)
        except urllib.error.HTTPError as e: return e.code, e.read()
    def test_happy_path(self):
        code, body = self.post()
        self.assertEqual(code, 200)
        self.assertIn('green', str(body))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]['messages'], [{'role':'user','content':'hello'}])
    def test_auth_and_origin_no_upstream(self):
        self.assertEqual(self.post(token='wrong')[0], 401)
        self.assertEqual(self.post(origin='https://untrusted.example')[0], 403)
        self.assertEqual(self.calls, [])
    def test_privacy_no_upstream(self):
        self.assertEqual(self.post('Authorization: Bearer synthetic_secret_token_123456789')[0], 400)
        self.assertEqual(self.calls, [])
    def test_mcp_unknown_field(self):
        result = aihub_mcp.handle_rpc_message({'id':1,'method':'tools/call','params':{'name':'academy_list_lore','arguments':{'unknown':True}}})
        self.assertEqual(result['error']['code'], -32602)

    def test_401_and_429_break_circuit(self):
        for status in (401, 429):
            with self.subTest(status=status):
                router.reset_shared_guards()
                self.upstream_status = status
                self.calls.clear()
                for _ in range(3 if status == 401 else 1):
                    self.post()
                count = len(self.calls)
                self.assertGreater(count, 0)
                self.post()
                self.assertEqual(len(self.calls), count)

    def test_benchmark_tokens_and_negative_controls(self):
        self.assertEqual(eval_bench._extract_token_counts({'prompt_tokens':7, 'completion_tokens':2}), (7,2,9))
        dataset = eval_bench.load_dataset()
        self.assertTrue(dataset['negative_controls'])

    def test_squad_prompt_chars_match_sent_workers(self):
        squad.run_squad('review sample', platform='xai', roles=['brief', 'much longer reviewer role'], worker_model='grok-3-mini', lead_model='grok-3-mini', archive=False, state_dir=Path(self.tmp.name))
        rows = [json.loads(line) for line in (Path(self.tmp.name) / 'ledger.jsonl').read_text().splitlines()]
        workers = [r for r in rows if r.get('tier') == 'squad_worker']
        sent = [len(c['messages'][-1]['content']) for c in self.calls[:2]]
        self.assertEqual(len(workers), 2)
        self.assertEqual(sorted(r['prompt_chars'] for r in workers), sorted(sent))
