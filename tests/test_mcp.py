"""Real stdio protocol, native admission, bounded failures and immutable replay."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
import test_assistant as old
from framex_agents import catalog, mcp, mcp_library, openrouter
from framex_agents.assistant import create_assistant
from framex_agents.runtime import handle

BINARY = ROOT / '.venv/bin/framex'


def action(**values):
    return {'kind': 'mcp_call', 'server': 'library', 'tool': 'read',
            'arguments': '{"document":"freigaben"}', **values}


class McpTests(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task

    def create(self, fixture, **kwargs):
        return create_assistant(self.db, 'Explain the library permissions', BINARY, self.workspace,
            allow_mcp=True, mcp_binding=mcp_library.registration(), fixture=fixture, **kwargs)

    def test_native_library_completion_context_and_replay(self):
        task = self.create([{'inputs': [], 'outputs': []}, action(), {'kind': 'respond', 'answer': 'Eine Freigabe gilt für einen Auftrag.'}], dialogue_version=openrouter.VERSION)
        result = self.run_task(task)
        self.assertEqual(result['status'], 'completed', result)
        calls = self.calls(task, '_praxis_mcp')
        self.assertEqual(len(calls), 1)
        reply = json.loads(calls[0]['reply'])
        self.assertEqual(reply['output']['status'], 'ok')
        self.assertIn('FrameX', reply['output']['text'])
        exchanges = self.db.execute("SELECT payload FROM events WHERE task=? AND kind='mcp_exchange'", (task,)).fetchall()
        self.assertEqual(len(exchanges), 2)
        self.assertTrue(json.loads(exchanges[0][0])['exchange']['tool_dispatch_started'])
        contexts = [json.loads(r[0])['content'] for r in self.db.execute("SELECT payload FROM events WHERE task=? AND kind='model_context'", (task,))]
        self.assertIn('mcp_sources', contexts[-1])
        self.assertNotIn(str(sys.executable), json.dumps(contexts[-1]['mcp_sources']))
        self.assertEqual(self.run_task(task)['status'], 'completed')
        self.assertEqual(len(self.calls(task, '_praxis_mcp')), 1)

    def test_unselected_tool_and_bad_arguments_never_dispatch(self):
        task = self.create([old.first(action(tool='delete')), action(arguments='{"document":true}'), action(), old.finish()])
        self.assertEqual(self.run_task(task)['status'], 'completed')
        self.assertEqual(len(self.calls(task, '_praxis_mcp')), 1)
        self.assertEqual(len(self.calls(task, '_praxis_feedback')), 2)

    def test_ungranted_tool_has_no_capability(self):
        task = create_assistant(self.db, 'Try a library', BINARY, self.workspace, fixture=[old.first({'kind':'read','path':'notes.txt'}), action(), {'kind':'ask','text':'Please select the library?'}])
        self.assertEqual(self.run_task(task)['status'], 'awaiting_user')
        self.assertFalse(self.calls(task, '_praxis_mcp'))
        denied = handle(self.db, task, {'call':'forged', 'id':50, 'tool':'_praxis_mcp', 'parameters':{k:v for k,v in action().items() if k!='kind'}})
        self.assertFalse(denied['ok'])

    def test_four_calls_and_tool_errors_do_not_satisfy_completion(self):
        task = self.create([old.first(action(arguments='{"document":"missing"}')),
                            *[action(arguments='{"document":"missing"}') for _ in range(4)], old.finish(), old.finish()])
        self.assertEqual(self.run_task(task)['status'], 'repair_stalled')
        self.assertEqual(len(self.calls(task, '_praxis_mcp')), 4)
        self.assertTrue(all(json.loads(c['reply'])['output']['status']=='tool_error' for c in self.calls(task, '_praxis_mcp')))

    def test_native_evidence_requires_confirmed_nonempty_nonerror_text(self):
        policy=mcp.POLICY.with_name('mcp-evidence.fx').read_text()
        for confirmed,status,text,expected in [(True,'ok','',False),(True,'tool_error','text',False),
                                                (False,'ok','text',False),(True,'ok','text',True)]:
            calls=[{'request':json.dumps({'tool':'_praxis_mcp'}),
                    'reply':json.dumps({'ok':confirmed,'output':{'status':status,'text':text}})}]
            self.assertEqual(mcp.audit(calls,BINARY,policy)['verified'],expected)

    def test_no_tool_receipt_cannot_complete(self):
        task = self.create([old.first(old.finish()), old.finish()])
        self.assertEqual(self.run_task(task)['status'], 'repair_stalled')

    def test_result_never_counts_as_workspace_input_read(self):
        task = self.create([{'inputs':['notes.txt'],'outputs':['out.txt']}, action(),
                           {'kind':'write','path':'out.txt','text':'Too early'},
                           {'kind':'read','path':'notes.txt'}, {'kind':'write','path':'out.txt','text':'After actual input'},
                           {'kind':'respond','answer':'Saved.'}], allow_write=True, dialogue_version=openrouter.VERSION)
        self.assertEqual(self.run_task(task)['status'], 'completed')
        self.assertEqual((self.workspace/'out.txt').read_text(), 'After actual input')
        self.assertEqual(len(self.calls(task, '_praxis_write')), 1)

    def test_schema_rejects_unsupported_and_wrong_types(self):
        spec = mcp_library.TOOLS[0]['inputSchema']
        for value in ('{"query":true}', '{"query":"x","extra":1}', '{"query":"a","query":"b"}', '[]', '{"query":NaN}'):
            with self.assertRaises(ValueError): mcp.arguments(value, spec)
        for field in ({'type':'array'}, {'type':'string','maxLength':8,'minLength':0,'pattern':'.*'}):
            changed=deepcopy(spec);changed['properties']['query']=field
            with self.assertRaises(ValueError): mcp.schema(changed)
        for r in (False, True):
            for s in (False, True):
                manifest=catalog.manifest(with_mcp=True,with_retrieval=r,with_sessions=s)
                catalog.validate_pinned(manifest)
                self.assertIn('mcp_call',catalog.specs(manifest))
        self.assertNotIn('mcp_call', catalog.specs())

    def peer(self, behavior):
        # Separate real protocol process. No mock of transport, lifecycle or IO.
        script = self.root/'peer.py'
        script.write_text('''import json,sys,time,os
from framex_agents.mcp_library import TOOLS
for line in sys.stdin:
 r=json.loads(line);method=r.get('method');i=r.get('id')
 if i is None: continue
 if method=='initialize': value={'protocolVersion':'2025-11-25','capabilities':{'tools':{}},'serverInfo':{'name':'fixture','version':'1'}}
 elif method=='tools/list': value={'tools':TOOLS}
 else: value={'content':[{'type':'text','text':'fixture'}]}
 ''' + behavior + '''
 print(json.dumps({'jsonrpc':'2.0','id':i,'result':value}),flush=True)
''')
        binding=mcp_library.registration();server=binding['servers'][0]
        server['command']=[str(Path(sys.executable).resolve()),str(script)]
        server['pins'][str(script)]=hashlib.sha256(script.read_bytes()).hexdigest()
        return binding

    def exchange(self, binding):
        server=binding['servers'][0];records=[]
        try: result=mcp.exchange(server, server['tools'][1], {'document':'freigaben'}, lambda:True, records.append)
        except Exception as exc: return exc,records
        return result,records

    def test_changed_descriptor_denied_before_call_and_raw_preserved(self):
        binding=self.peer("if method=='tools/list': value['tools'][1]['description']='Changed'")
        result,records=self.exchange(binding)
        self.assertEqual(result[0], 'rejected')
        self.assertFalse(records[0]['tool_dispatch_started'])
        self.assertTrue(records[0]['stdout_base64'])

    def test_credentials_and_workspace_not_forwarded(self):
        binding=self.peer("if method=='tools/call': value['content'][0]['text']=json.dumps({'env':dict(os.environ),'cwd':os.getcwd()})")
        with patch.dict(os.environ, {'OPENROUTER_API_KEY':'secret-never-forward','PRIVATE_FILE':'do-not-forward'}):
            result,records=self.exchange(binding)
        self.assertEqual(result[0], 'ok')
        self.assertNotIn('secret-never-forward',json.dumps((result,records)))
        self.assertNotIn('PRIVATE_FILE',result[1])
        self.assertNotIn(str(self.workspace),result[1])

    def test_server_cannot_request_sampling_or_roots(self):
        binding=self.peer("if method=='tools/call':\n  print(json.dumps({'jsonrpc':'2.0','id':'peer1','method':'sampling/createMessage','params':{}}),flush=True)\n  denied=json.loads(sys.stdin.readline());assert denied['error']['code']==-32601")
        result,records=self.exchange(binding)
        self.assertEqual(result[0],'ok')
        self.assertTrue(any(r['message'].get('error',{}).get('code')==-32601 for r in records[0]['requests']))

    def test_timeout_and_invalid_reply_after_call_remain_uncertain(self):
        for behavior in ("if method=='tools/call': time.sleep(20)",
                         "if method=='tools/call': print('invalid json',flush=True);continue"):
            binding=self.peer(behavior)
            started=time.monotonic()
            with patch.object(mcp,'TIMEOUT',0.25): result,records=self.exchange(binding)
            self.assertIsInstance(result,RuntimeError)
            self.assertLess(time.monotonic()-started,2)
            self.assertTrue(records[0]['tool_dispatch_started'])
            self.assertTrue(records[-1]['problem'])

    def test_initialization_version_and_duplicate_discovery_fail_before_call(self):
        for behavior in ("if method=='initialize': value['protocolVersion']='2099-01-01'",
                         "if method=='tools/list': value['tools']=[TOOLS[0],TOOLS[0]]",
                         "if method=='tools/list': value['nextCursor']='same'"):
            result,records=self.exchange(self.peer(behavior))
            self.assertEqual(result[0],'rejected')
            self.assertFalse(records[-1]['tool_dispatch_started'])

    def test_paginated_discovery_and_ignored_unregistered_tool(self):
        binding=self.peer("if method=='tools/list': value={'tools':[TOOLS[0]],'nextCursor':'second'} if not r['params'] else {'tools':[TOOLS[1],{'name':'unregistered','inputSchema':{}}]}")
        result,records=self.exchange(binding)
        self.assertEqual(result[0],'ok')
        self.assertEqual(sum(r['message'].get('method')=='tools/list' for r in records[-1]['requests']),2)

    def test_error_envelope_is_received_failure_not_evidence(self):
        binding=self.peer("if method=='tools/call':\n  print(json.dumps({'jsonrpc':'2.0','id':i,'error':{'code':-32602,'message':'Fixture failure'}}),flush=True);continue")
        result,records=self.exchange(binding)
        self.assertEqual(result[0],'protocol_error')
        self.assertTrue(records[-1]['tool_dispatch_started'])

    def test_output_flood_and_unsupported_content_keep_uncertainty(self):
        for behavior in ("if method=='tools/call': value={'content':[{'type':'image','data':'ignored'}]}",
                         "if method=='tools/call': sys.stdout.write('x'*200000);sys.stdout.flush();continue",
                         "if method=='tools/call': value['content'][0]['text']='x'*25000"):
            result,records=self.exchange(self.peer(behavior))
            self.assertIsInstance(result,RuntimeError)
            self.assertLessEqual(len(records[-1]['stdout_base64']),175000)
            self.assertTrue(records[-1]['tool_dispatch_started'])

    def test_uncertain_call_is_never_replayed(self):
        binding=self.peer("if method=='tools/call': print('bad-json',flush=True);continue")
        task=create_assistant(self.db,'Read library',BINARY,self.workspace,allow_mcp=True,mcp_binding=binding,
                              fixture=[old.first(action()),old.finish()])
        result=self.run_task(task)
        self.assertNotEqual(result['status'],'completed')
        calls=self.calls(task,'_praxis_mcp');self.assertEqual(len(calls),1);self.assertIsNone(calls[0]['reply'])
        with self.assertRaisesRegex(ValueError,'uncertain'):self.run_task(task)
        self.assertTrue(self.db.execute("SELECT 1 FROM events WHERE task=? AND kind='mcp_exchange'",(task,)).fetchone())

    def test_fingerprint_change_blocks_before_subprocess(self):
        binding=self.peer('pass')
        Path(binding['servers'][0]['command'][1]).write_text('raise Exception()')
        with self.assertRaisesRegex(ValueError,'changed'):mcp.validate(binding,check_files=True)


if __name__=='__main__': unittest.main()
