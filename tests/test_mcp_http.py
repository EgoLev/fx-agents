"""Real HTTP/SSE leaf, native admission/evidence and preserved uncertain calls."""
from copy import deepcopy
import base64
import json
import os
import socket
import ssl
import subprocess
import unittest
from unittest.mock import patch
import test_assistant as old
from framex_agents import mcp, mcp_http, mcp_library, mcp_tavily
from framex_agents.assistant import create_assistant
import sys as _sys  # noqa: E402
from pathlib import Path as _Path  # noqa: E402
_sys.path.insert(0, str(_Path(__file__).resolve().parent / "helpers"))  # fake MCP servers for the tests
from mcp_http_fixture import Fixture, KEY


def action(**changes):
    return {'kind':'mcp_call','server':'internet','tool':'tavily_search','arguments':'{"query":"Park information"}',**changes}


class HttpTests(unittest.TestCase):
    setUp=old.HybridTests.setUp
    run_task=old.HybridTests.run_task
    calls=old.HybridTests.calls

    def fixture(self, mode='sse'):
        fixture=Fixture(mode);self.addCleanup(fixture.close)
        env=patch.dict(os.environ,{'MCP_TEST_TOKEN':KEY,'OPENROUTER_API_KEY':'never-forward-model-credential'})
        env.start();self.addCleanup(env.stop)
        return fixture

    def create(self, binding, fixture):
        return create_assistant(self.db,'Find public park information',old.BINARY,self.workspace,
            allow_internet=True,mcp_binding=binding,fixture=fixture)

    def exchange(self, fixture, *, alive=lambda:True):
        binding=fixture.binding();records=[];server=binding['servers'][0]
        try: result=mcp.exchange(server,server['tools'][0],{'query':'Park information'},alive,records.append)
        except RuntimeError as exc: result=exc
        return result,records

    def test_json_and_sse_real_native_completion_and_replay(self):
        for mode in ('json','sse','open_sse','mixed_sse','empty'):
            with self.subTest(mode=mode):
                peer=self.fixture(mode);task=self.create(peer.binding(),[old.first(action()),old.finish('Results received')])
                result=self.run_task(task)
                self.assertEqual(result['status'],'completed',result)
                self.assertEqual(len(peer.calls),1)
                sent=peer.calls[0]['params']['arguments']
                self.assertEqual(sent,mcp_tavily.FIXED|{'query':'Park information'})
                self.assertEqual(len(self.calls(task,'_praxis_mcp')),1)
                events=[json.loads(r[0])['exchange'] for r in self.db.execute("SELECT payload FROM events WHERE task=? AND kind='mcp_exchange'",(task,))]
                self.assertEqual(events[0]['phase'],'response_received_before_validation')
                self.assertEqual(len(events[0]['http']),4)
                self.assertTrue(all(e.get('complete') for e in events[0]['http']))
                for event in events:
                    self.assertNotIn(KEY,json.dumps(event));self.assertNotIn('synthetic-session-',json.dumps(event))
                    self.assertNotIn(KEY,base64.b64decode(event['stdout_base64']).decode())
                self.assertEqual(self.run_task(task)['status'],'completed');self.assertEqual(len(peer.calls),1)
                self.assertIsNone(peer.requests[0]['session'])
                self.assertTrue(all(r['session'] for r in peer.requests[1:]))

    def test_native_grants_fields_and_four_attempt_bound(self):
        peer=self.fixture('tool_error')
        task=self.create(peer.binding(),[old.first(action(tool='unselected_write')),action(arguments='{"query":"x","max_results":100}'),
                                        *[action() for _ in range(5)],old.finish(),old.finish()])
        self.assertEqual(self.run_task(task)['status'],'repair_stalled')
        self.assertEqual(len(peer.calls),4)
        self.assertEqual(len(self.calls(task,'_praxis_feedback')),3)

    def test_library_does_not_satisfy_internet_and_each_source_required(self):
        peer=self.fixture();binding=peer.binding()
        binding['servers']+=mcp_library.registration()['servers']
        read={'kind':'mcp_call','server':'library','tool':'read','arguments':'{"document":"freigaben"}'}
        task=self.create(binding,[old.first(read),old.finish(),action(),old.finish()])
        self.assertEqual(self.run_task(task)['status'],'completed')
        self.assertEqual(len(self.calls(task,'_praxis_audit')),2)
        self.assertEqual(len(peer.calls),1)

    def test_descriptor_drift_and_missing_or_expired_credentials_refuse_before_tool(self):
        for mode in ('drift','auth'):
            peer=self.fixture(mode);result,records=self.exchange(peer)
            self.assertIn(result[0],{'rejected','authentication_required'});self.assertFalse(peer.calls)
            self.assertFalse(records[-1]['tool_dispatch_started'])
        peer=self.fixture()
        with patch.dict(os.environ,{'MCP_TEST_TOKEN':''}): result,records=self.exchange(peer)
        self.assertEqual(result[0],'rejected');self.assertFalse(peer.requests)

    def test_operator_key_rotation_new_call_only(self):
        peer=self.fixture();result,_=self.exchange(peer);self.assertEqual(result[0],'ok')
        peer.key='rotated-synthetic-mcp-key-9876543210'
        with patch.dict(os.environ,{'MCP_TEST_TOKEN':peer.key}): result,_=self.exchange(peer)
        self.assertEqual(result[0],'ok');self.assertEqual(len(peer.calls),2)

    def test_explicit_call_auth_rejection_is_a_failed_receipt(self):
        peer=self.fixture('call_auth');result,records=self.exchange(peer)
        self.assertEqual(result[0],'authentication_required');self.assertTrue(records[0]['tool_dispatch_started'])

    def test_provider_query_preserved_separately_and_legacy_profile_remains_strict(self):
        peer=self.fixture('query_rewrite');result,records=self.exchange(peer)
        self.assertEqual(result[0],'ok')
        data=json.loads(result[1]);self.assertEqual(data['version'],'tavily-search-2')
        self.assertEqual(data['query'],'Park information');self.assertEqual(data['provider_query'],'information')
        raw=mcp_http.frames(base64.b64decode(records[0]['http'][-1]['body_base64']))[0]['result']
        with self.assertRaises(ValueError):mcp_tavily.project(raw,'Park information',profile='tavily-search-1')

    def test_native_refusal_stops_same_service_repetition_without_uncertainty(self):
        for mode in ('rate_limit','http_rate','auth','drift'):
            with self.subTest(mode=mode):
                peer=self.fixture(mode)
                task=self.create(peer.binding(),[old.first(action()),action(),{'kind':'ask','text':'The selected service is unavailable. Please try later.'}])
                self.assertEqual(self.run_task(task)['status'],'awaiting_user')
                calls=self.calls(task,'_praxis_mcp');self.assertEqual(len(calls),1)
                reply=json.loads(calls[0]['reply'])
                self.assertTrue(reply['ok'])
                self.assertIn(reply['output']['status'],{'rate_limited','authentication_required','rejected'})
                self.assertEqual(len(peer.calls),1 if mode in {'rate_limit','http_rate'} else 0)
                feedback=self.calls(task,'_praxis_feedback');self.assertEqual(len(feedback),1)
                self.assertIn('recorded refusal',feedback[0]['request'])

    def test_dispatched_bad_replies_remain_uncertain_without_retry(self):
        for mode in ('wrong_id','expired','redirect','partial','huge','mismatch','unsafe_url','changed','server_request'):
            with self.subTest(mode=mode):
                peer=self.fixture(mode);result,records=self.exchange(peer)
                self.assertIsInstance(result,RuntimeError);self.assertEqual(len(peer.calls),1)
                self.assertTrue(records[-1]['http']);self.assertTrue(records[-1]['tool_dispatch_started'])

    def test_timeout_keeps_partial_capture_and_leaves_durable_intention(self):
        peer=self.fixture('timeout');task=self.create(peer.binding(),[old.first(action()),old.finish()])
        result=self.run_task(task)
        self.assertNotEqual(result.get('status'),'completed')
        self.assertIsNone(self.calls(task,'_praxis_mcp')[0]['reply'])
        self.assertEqual(len(peer.calls),1)
        raw=self.db.execute("SELECT payload FROM events WHERE task=? AND kind='mcp_exchange' ORDER BY seq DESC LIMIT 1",(task,)).fetchone()
        event=json.loads(raw[0])['exchange'];self.assertTrue(event['http'][-1]['body_base64'])
        with self.assertRaises(Exception):self.run_task(task)
        self.assertEqual(len(peer.calls),1)

    def test_credential_echo_withheld_even_escaped_and_clipped(self):
        peer=self.fixture('echo');result,records=self.exchange(peer)
        self.assertIsInstance(result,RuntimeError)
        event=records[-1];self.assertEqual(event['http'][-1]['error'],'credential_echo_withheld')
        self.assertNotIn(KEY,json.dumps(event));self.assertNotIn(KEY,base64.b64decode(event['stdout_base64']).decode())
        escaped=''.join('\\u%04x'%ord(c) for c in KEY)
        self.assertTrue(mcp_http.credential_echo(('data: {"text":"'+escaped+'"}\n\n').encode(),{},KEY))
        self.assertTrue(mcp_http.credential_echo(KEY[:20].encode(),{},KEY))

    def test_source_injection_is_data_and_no_extra_environment(self):
        peer=self.fixture();result,records=self.exchange(peer)
        self.assertEqual(result[0],'ok');self.assertIn('<script>',result[1])
        self.assertNotIn('never-forward-model-credential',json.dumps(records))
        with patch('framex_agents.mcp.subprocess.Popen', wraps=mcp.subprocess.Popen) as spawn:
            result,_=self.exchange(peer)
            env=spawn.call_args.kwargs['env']
            self.assertEqual(env['MCP_TEST_TOKEN'],KEY);self.assertNotIn('OPENROUTER_API_KEY',env)

    def test_endpoint_descriptor_and_argument_validation(self):
        for url in ('https://user:secret@example.org/mcp','https://example.org/mcp?token=x','http://example.org/mcp','https://10.0.0.1/mcp','https://example.org/mcp#fragment'):
            binding=mcp_tavily.registration();binding['servers'][0]['endpoint']=url
            with self.assertRaises(ValueError):mcp.validate(binding)
        for key in ('PATH','PYTHONPATH','LD_PRELOAD'):
            binding=mcp_tavily.registration();binding['servers'][0]['key_env']=key
            with self.assertRaises(ValueError):mcp.validate(binding)
        binding=mcp_tavily.registration();binding['servers'][0]['tools'][0]['fixedArguments']['query']='override'
        with self.assertRaises(ValueError):mcp.validate(binding)
        tool=mcp_tavily.registration()['servers'][0]['tools'][0]
        for value in ('{"query":" "}',json.dumps({'query':'ü'*201}),'{"query":"x","max_results":8}'):
            with self.assertRaises(ValueError):mcp.checked_arguments(value,tool)

    def test_dns_private_address_rejected_and_multiline_sse(self):
        parts,port,local=mcp_http.endpoint('https://public.example/mcp')
        with patch('socket.getaddrinfo',return_value=[(socket.AF_INET,socket.SOCK_STREAM,6,'',('127.0.0.1',443))]):
            with self.assertRaises(ValueError):mcp_http.resolved(parts,port,local)
        self.assertEqual(mcp_http.frames(b': hi\r\n\r\nevent: message\r\ndata: {"id":1,\r\ndata: "result":{}}\r\n\r\n'),[{'id':1,'result':{}}])
        for ending in (b'\n\r\n', b'\r\n\n', b'\r\r\n'):
            self.assertEqual(mcp_http.frames(b'event: message\r\ndata: {"id":2,"result":{}}'+ending),[{'id':2,'result':{}}])
        self.assertEqual(mcp_http.frames(b'data: {"id":2}\r\n'),[])
        # Unicode text separators inside JSON strings are data, not SSE lines.
        self.assertEqual(mcp_http.frames('data: {"id":2,"result":"a\u2028b"}\n\n'.encode()),[{'id':2,'result':'a\u2028b'}])

    def test_tls_certificate_verified_and_proxy_ca_environment_not_inherited(self):
        key,cert=self.root/'key.pem',self.root/'cert.pem'
        subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=127.0.0.1',
            '-addext','subjectAltName=IP:127.0.0.1','-keyout',str(key),'-out',str(cert)],
            check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10)
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.load_cert_chain(cert,key)
        peer=Fixture(tls=context);self.addCleanup(peer.close)
        with patch.dict(os.environ,{'MCP_TEST_TOKEN':KEY,'SSL_CERT_FILE':str(cert),'HTTPS_PROXY':'http://127.0.0.1:1'}):
            result,records=self.exchange(peer)
        self.assertEqual(result[0],'rejected');self.assertFalse(peer.requests)
        self.assertEqual(records[-1]['http'][0]['error'],'SSLCertVerificationError')
        plain=self.fixture()
        with patch.dict(os.environ,{'HTTP_PROXY':'http://127.0.0.1:1','HTTPS_PROXY':'http://127.0.0.1:1'}):
            result,_=self.exchange(plain)
        self.assertEqual(result[0],'ok')


if __name__=='__main__':unittest.main()
