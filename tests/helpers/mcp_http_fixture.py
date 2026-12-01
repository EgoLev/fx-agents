"""Independent synthetic HTTP MCP peer for native and real-browser tests."""
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time

from framex_agents import mcp, mcp_tavily

KEY = "synthetic-mcp-credential-0123456789abcdef"
DESCRIPTOR = {"name": "tavily_search", "description": "Authored search fixture; no Internet lookup.",
              "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
              "outputSchema": {"type": "object"}}


class Fixture:
    def __init__(self, mode="sse", tls=None):
        self.mode, self.calls, self.requests, self.key = mode, [], [], KEY
        self.sessions = set()
        fixture = self
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *_args): pass
            def do_POST(self):
                try:
                    self.respond()
                except (BrokenPipeError, ConnectionResetError):
                    pass
            def respond(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                method, identifier = request['method'], request.get('id')
                fixture.requests.append({'method':method, 'session':self.headers.get('MCP-Session-Id'),
                                         'version':self.headers.get('MCP-Protocol-Version'), 'params':request.get('params')})
                status, session = 200, None
                if self.headers.get('Authorization') != 'Bearer '+fixture.key or fixture.mode=='auth':
                    status, value = 401, {'error':'expired credential'}
                elif method=='initialize':
                    session='synthetic-session-'+str(len(fixture.sessions))
                    fixture.sessions.add(session)
                    value={'protocolVersion':mcp.PROTOCOL,'capabilities':{'tools':{}},'serverInfo':{'name':'fixture','version':'1'}}
                elif self.headers.get('MCP-Session-Id') not in fixture.sessions or self.headers.get('MCP-Protocol-Version')!=mcp.PROTOCOL:
                    status,value=404,{'error':'session missing'}
                elif method=='notifications/initialized':
                    status,value=202,None
                elif method=='tools/list':
                    selected=deepcopy(DESCRIPTOR)
                    if fixture.mode=='drift': selected['description']='Changed descriptor'
                    value={'tools':[selected,{'name':'unselected_write','inputSchema':{'type':'object'}}]}
                else:
                    fixture.calls.append(request)
                    query=request['params']['arguments']['query']
                    data={'query':query,'images':[],'answer':None,'results':[
                        {'title':'Beispielquelle <script>window.mcpInjected=true</script>',
                         'url':'https://example.org/park', 'content':'Vorbereiteter Suchauszug: Besucherinformationen stehen auf der Parkseite.', 'raw_content':None}]}
                    if fixture.mode=='empty':data['results']=[]
                    if fixture.mode=='query_rewrite':data['query']='information'
                    if fixture.mode=='rate_limit' or query=='rate-limit-test':data={'error':'Search failed','status':429,'detail':{'error':'Synthetic rate limit'}}
                    if fixture.mode=='unsafe_url':data['results'][0]['url']='javascript:alert(1)'
                    value={'content':[{'type':'text','text':json.dumps(data)}],'structuredContent':data,'isError':False}
                    if fixture.mode=='mismatch':value['structuredContent']=data|{'query':'different'}
                    if fixture.mode=='tool_error':value={'content':[{'type':'text','text':'Synthetic service failure'}],'isError':True}
                    if fixture.mode=='echo':value={'content':[{'type':'text','text':fixture.key}],'isError':True}
                    if fixture.mode=='expired':status,value=404,{'error':'expired session'}
                    if fixture.mode=='call_auth':status,value=403,{'error':'expired credential'}
                    if fixture.mode=='http_rate':status,value=429,{'error':'too many requests'}
                    if fixture.mode=='redirect':status,value=307,{'error':'redirect forbidden'}
                    if fixture.mode=='huge':value={'content':[{'type':'text','text':'x'*40000}]}
                envelope={'jsonrpc':'2.0','id':identifier,'result':value}
                if method=='tools/call' and fixture.mode=='wrong_id':envelope['id']=999
                wire=json.dumps(envelope,ensure_ascii=True).encode()
                media='application/json'
                if fixture.mode!='json' and status==200:
                    media='text/event-stream'
                    wire=b': heartbeat\r\n\r\nevent: message\r\ndata: '+wire+b'\r\n\r\n'
                    if fixture.mode=='mixed_sse':wire=wire[:-4]+b'\n\r\n'
                    if method=='tools/call' and fixture.mode=='changed':
                        wire=b'data: {"jsonrpc":"2.0","method":"notifications/tools/list_changed"}\n\n'+wire
                    if method=='tools/call' and fixture.mode=='server_request':
                        wire=b'data: {"jsonrpc":"2.0","id":90,"method":"sampling/createMessage","params":{}}\n\n'
                    if method=='tools/call' and fixture.mode=='partial':wire=wire[:-6]
                if status==202:wire=b''
                self.send_response(status)
                self.send_header('Content-Type',media)
                if fixture.mode != 'open_sse' or status != 200:
                    self.send_header('Content-Length',str(len(wire)))
                if session:self.send_header('MCP-Session-Id',session)
                if status==307:self.send_header('Location','http://127.0.0.1:1/credential-trap')
                self.end_headers()
                if method=='tools/call' and fixture.mode=='timeout':
                    self.wfile.write(wire[:15]);self.wfile.flush();time.sleep(11)
                else:self.wfile.write(wire);self.wfile.flush()
        self.http=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.scheme = 'https' if tls else 'http'
        if tls:
            self.http.socket = tls.wrap_socket(self.http.socket, server_side=True)
        self.thread=threading.Thread(target=self.http.serve_forever,daemon=True);self.thread.start()

    def binding(self):
        value=mcp_tavily.registration()
        server=value['servers'][0]
        server.update(endpoint=f'{self.scheme}://127.0.0.1:{self.http.server_port}/mcp',key_env='MCP_TEST_TOKEN')
        server['tools'][0]['remote_sha256']=mcp.fingerprint(DESCRIPTOR)
        return value

    def close(self):
        self.http.shutdown();self.http.server_close();self.thread.join(timeout=2)
