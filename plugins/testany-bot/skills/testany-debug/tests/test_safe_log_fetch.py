"""Frozen safety expectations; HTTP is always mocked, never contacted."""
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/safe_log_fetch.py'
HOST = '00000000-0000-4000-8000-000000000001.tr.testany.io'
URL = f'https://{HOST}/api/v2/logproxy/internal/view?sign=FAKE_SIGNATURE&a=1'


class Response(io.BytesIO):
    status = 200
    headers = {}


class SafeLogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('safe_log', SCRIPT)
        cls.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.module)

    def parse(self, payload):
        return self.module.parse_payload(payload, HOST)

    def test_structured_request_preserves_signature(self):
        req = self.parse({'url':URL,'headers':{'Authorization':'Bearer FAKE_TOKEN'}})
        self.assertEqual(req['url'], URL)
        self.assertEqual(req['headers']['Authorization'], 'Bearer FAKE_TOKEN')

    def test_quoted_curl_and_flags(self):
        req = self.parse({'curlCommand':f"curl -sSf --request GET --url '{URL}' -H 'sign: FAKE_TOKEN'"})
        self.assertEqual(req['url'], URL)
        self.assertEqual(req['headers']['sign'], 'FAKE_TOKEN')

    def test_china_runtime_domain(self):
        host = HOST.replace('testany.io', 'testany.com.cn')
        req = self.module.parse_payload({'logUrl':URL.replace(HOST, host)}, host)
        self.assertIn(host, req['url'])

    def test_line_continuations(self):
        req = self.parse({'curlCommand':f"curl \\\n --url '{URL}' \\\n -H 'sign: FAKE_TOKEN'"})
        self.assertEqual(req['url'], URL)

    def test_rejects_shell_operators_and_expansion(self):
        for suffix in ('; touch marker',' | sh',' && echo x',' > marker',' $(touch marker)',' `touch marker`','\necho x'):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                self.parse({'curlCommand':f"curl '{URL}'" + suffix})

    def test_rejects_unsafe_or_unknown_options(self):
        for option in ('-o marker','--output marker','--config file','--insecure','--proxy https://proxy.testany.io','--netrc','-L','--location','--data x','-X POST','--next','--resolve x','--upload-file x','--header @file'):
            with self.subTest(option=option), self.assertRaises(ValueError):
                self.parse({'curlCommand':f"curl '{URL}' {option}"})

    def test_rejects_multiple_urls(self):
        with self.assertRaises(ValueError):
            self.parse({'curlCommand':f"curl '{URL}' '{URL}'"})

    def test_rejects_untrusted_or_mismatched_targets(self):
        urls = [URL.replace('https:', 'http:'), URL.replace(HOST, HOST+'.evil.example'), URL.replace(HOST, 'other.tr.testany.io'), URL.replace(HOST, '127.0.0.1'), URL.replace(HOST, 'user@'+HOST), URL.replace(HOST, HOST+':444'), URL+'#fragment', URL.replace('/api/v2/logproxy/internal/view','/admin'), URL.replace(HOST, HOST+'.'), URL.replace(HOST, HOST+'\\@evil.example')]
        for url in urls:
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.parse({'url':url})

    def test_rejects_invalid_expected_host(self):
        for host in ('evil.example','testany.io','127.0.0.1','x.testany.io','user@'+HOST):
            with self.subTest(host=host), self.assertRaises(ValueError):
                self.module.parse_payload({'url':URL},host)

    def test_rejects_header_injection_and_transport_headers(self):
        for headers in ({'Authorization':'x\r\nHost: evil'},{'Host':HOST},{'Proxy-Authorization':'x'},{'Content-Length':'4'},{'Connection':'close'},{'Bad Name':'x'},{'Authorization':'x','authorization':'y'}):
            with self.subTest(headers=headers), self.assertRaises(ValueError):
                self.parse({'url':URL,'headers':headers})

    def test_rejects_conflicting_payload_sources(self):
        with self.assertRaises(ValueError):
            self.parse({'url':URL,'curlCommand':f"curl '{URL}&changed=1'"})
        with self.assertRaises(ValueError):
            self.parse({'url':URL,'logUrl':URL+'&changed=1','headers':{}})

    def test_rejects_malformed_payload(self):
        for payload in (None, [], {}, {'url':URL,'method':'POST'}, {'url':URL,'headers':['x']}, {'url':URL,'headers':{'sign':None}}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.parse(payload)

    def test_fetch_uses_https_without_proxies_or_redirects(self):
        req = self.parse({'url':URL})
        with patch.object(self.module.urllib.request, 'build_opener') as build:
            build.return_value.open.return_value = Response(b'example log')
            self.assertEqual(self.module.fetch_bytes(req), b'example log')
        handlers = build.call_args.args
        self.assertTrue(any(isinstance(h, self.module.urllib.request.ProxyHandler) and h.proxies == {} for h in handlers))
        redirect = next(h for h in handlers if isinstance(h, self.module.urllib.request.HTTPRedirectHandler))
        self.assertIsNone(redirect.redirect_request(None, None, 302, '', {}, 'https://evil.example'))

    def test_fetch_rejects_redirect_without_second_request(self):
        for status in (301,302,307,308):
            with self.subTest(status=status), patch.object(self.module.urllib.request,'build_opener') as build:
                response = Response(b'')
                response.status = status
                response.headers = {'Location':'https://evil.example/?sign=FAKE_SIGNATURE'}
                build.return_value.open.return_value = response
                with self.assertRaises(ValueError):
                    self.module.fetch_bytes(self.parse({'url':URL}))
                self.assertEqual(build.return_value.open.call_count, 1)

    def test_fetch_rejects_oversized_body(self):
        with patch.object(self.module.urllib.request,'build_opener') as build:
            build.return_value.open.return_value = Response(b'12345')
            with self.assertRaises(ValueError):
                self.module.fetch_bytes(self.parse({'url':URL}), max_bytes=4)

    def test_fetch_errors_do_not_leak_signed_url(self):
        with patch.object(self.module.urllib.request,'build_opener') as build:
            build.return_value.open.side_effect = OSError(URL)
            with self.assertRaises(ValueError) as error:
                self.module.fetch_bytes(self.parse({'url':URL}))
            self.assertNotIn('FAKE_SIGNATURE', str(error.exception))

    def test_cli_defaults_to_no_network_and_redacts(self):
        result = subprocess.run([sys.executable,str(SCRIPT),'--expected-host',HOST], input=json.dumps({'url':URL,'headers':{'Authorization':'Bearer FAKE_TOKEN'}}), text=True,capture_output=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertTrue(json.loads(result.stdout)['validated'])
        self.assertFalse(json.loads(result.stdout)['fetched'])
        self.assertNotIn('FAKE_SIGNATURE', result.stdout+result.stderr)
        self.assertNotIn('FAKE_TOKEN', result.stdout+result.stderr)

    def test_cli_rejects_without_echoing_payload(self):
        result = subprocess.run([sys.executable,str(SCRIPT),'--expected-host',HOST],input=json.dumps({'curlCommand':f"curl '{URL}'; echo FAKE_TOKEN"}),text=True,capture_output=True)
        self.assertNotEqual(result.returncode,0)
        self.assertNotIn('FAKE_SIGNATURE',result.stdout+result.stderr)
        self.assertNotIn('FAKE_TOKEN',result.stdout+result.stderr)

    def test_output_is_exclusive_and_private(self):
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / 'log.txt'
            self.module.save_private(dest,b'log')
            self.assertEqual(dest.stat().st_mode & 0o777,0o600)
            with self.assertRaises(FileExistsError):
                self.module.save_private(dest,b'new')
            self.assertEqual(dest.read_bytes(),b'log')

    def test_structured_fields_win_and_curl_text_is_not_read(self):
        for command in (f"curl -sS --connect-timeout 10 -o x '{URL}'", 'curl; touch marker'):
            with self.subTest(command=command):
                request = self.parse({'url':URL,'headers':{'sign':'A'},'curlCommand':command})
                self.assertEqual(request, {'url':URL,'headers':{'sign':'A'}})

    def test_current_mcp_format_for_environment_hosts(self):
        for environment in ('env1','env-two','e'):
            host = HOST.replace('testany.io', f'{environment}.testany.com.cn')
            for path in ('view','artifacts'):
                url = f'https://{host}/api/v2/logproxy/{path}?execution_id=e1'
                new = {'method':'GET','url':url,'headers':{'X-Testany-Runtime-Proof':'p'},
                       'curlCommand':'curl -sS -w x -o y "z"','notes':'n','expiresAt':'t'}
                old = {'logUrl':url,'curlCommand':f"curl -s -H 'X-Operator-Id: u' '{url}'"}
                for payload in (new, old):
                    with self.subTest(host=host, path=path):
                        self.assertEqual(self.module.parse_payload(payload, host)['url'], url)

    def test_hosts_of_the_wrong_shape_and_other_paths_stay_refused(self):
        uuid = '00000000-0000-4000-8000-000000000001'
        for host in ('runtime.tr.env1.testany.com.cn', f'{uuid}.tr.env1.testany.io', f'{uuid}.tr.a.env1.testany.com.cn',
                     f'{uuid}.env1.testany.com.cn', f'{uuid}.tr.env1.testany.com.cn.', f'{uuid}.tr.env1.testany.com.cn.evil.example',
                     f'{uuid}.tr.-env.testany.com.cn', f'x.{uuid}.tr.env1.testany.com.cn', f'{uuid}.tr..testany.com.cn',
                     f'{uuid}.tr.env1.example.com.cn', f'{uuid[:-1]}.tr.env1.testany.com.cn'):
            with self.subTest(host=host), self.assertRaises(ValueError):
                self.module.parse_payload({'url':f'https://{host}/api/v2/logproxy/view'}, host)
        expected = f'{uuid}.tr.env1.testany.com.cn'
        with self.assertRaises(ValueError):
            self.module.parse_payload({'url':f'https://{uuid}.tr.env2.testany.com.cn/api/v2/logproxy/view'}, expected)
        for path in ('/api/v2/logproxy/internal/artifacts','/api/v2/logproxy/view/','/api/v2/tssmgmt/credential/findCredentials'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.parse({'url':f'https://{HOST}{path}'})

    def failed_fetch(self, path, status, body, seconds=0):
        url = f'https://{HOST}/api/v2/logproxy/{path}?execution_id=e1'
        error = self.module.urllib.error.HTTPError(url, status, 'x', {}, io.BytesIO(body))
        with tempfile.TemporaryDirectory() as directory, patch.object(self.module.urllib.request,'build_opener') as build, \
                patch.object(self.module.time,'monotonic',side_effect=[0,0]+[seconds]*20):
            build.return_value.open.side_effect = error
            payload = Path(directory)/'payload.json'
            payload.write_text(json.dumps({'url':url,'headers':{'X-Testany-Runtime-Proof':'FAKE_TOKEN'}}))
            output = Path(directory)/'out'
            stderr = io.StringIO()
            argv = ['x','--payload',str(payload),'--expected-host',HOST,'--fetch','--output',str(output)]
            with patch.object(sys,'argv',argv), patch.object(sys,'stderr',stderr):
                code = self.module.main()
            self.assertFalse(output.exists())
        self.assertEqual(code, 3)
        self.assertNotIn('FAKE_TOKEN', stderr.getvalue())
        return json.loads(stderr.getvalue())

    def test_failures_say_which_kind(self):
        cases = (
            ('view',404,b'{"code":"execution_log_not_found"}',0,'There is no log'),
            ('view',404,b'',0,"Tell the user the status"),
            ('artifacts',404,b'',0,'may be no artifacts'),
            ('view',401,b'',0,'expired or was already used'),
            ('artifacts',401,b'',61,'too slow to fetch'),
            ('view',503,b'The runtime you selected tr1 is currently out of service',0,'runtime is offline'),
            ('view',503,b'<html>',0,"Tell the user the status"),
        )
        for path,status,body,seconds,expected in cases:
            with self.subTest(path=path,status=status,body=body):
                result = self.failed_fetch(path,status,body,seconds)
                self.assertEqual(result['status'], status)
                self.assertIn(expected, result['meaning'])
        offline = self.failed_fetch('view',503,b'{"message":"The runtime you selected tr1 is currently out of service"}')
        self.assertEqual(offline['message'],'The runtime you selected tr1 is currently out of service')
        self.assertEqual(self.failed_fetch('view',403,b'{"error_code":"authorization_denied","detail":"FAKE_TOKEN"}')['error_code'],'authorization_denied')

    def test_unreachable_is_never_called_nothing(self):
        error = self.module.FetchError(reason='unreachable')
        for path in ('/api/v2/logproxy/view','/api/v2/logproxy/artifacts'):
            text = self.module.meaning(error, path)
            self.assertIn("can't reach the runtime", text)
            self.assertIn("don't say that there is nothing", text)
            self.assertNotIn('There is no log', text)

    def test_connection_lost_during_download_is_a_cut_off(self):
        class Dropped(Response):
            def read1(self, size=-1):
                raise ConnectionResetError('FAKE_SIGNATURE')
        with tempfile.TemporaryDirectory() as directory, patch.object(self.module.urllib.request,'build_opener') as build:
            build.return_value.open.return_value = Dropped(b'')
            output = Path(directory)/'out'
            with self.assertRaises(self.module.FetchError) as error:
                self.module.download(self.parse({'url':URL}), output)
            self.assertEqual(error.exception.reason,'cut_off')
            self.assertIn('cut off', self.module.meaning(error.exception, '/api/v2/logproxy/view'))
            self.assertFalse(output.exists())

    def test_file_is_closed_before_it_is_removed(self):
        closed, remove, opened = [], self.module.os.unlink, self.module.open_private
        handles = []
        def open_and_keep(path):
            handles.append(opened(path))
            return handles[-1]
        def windows_like_unlink(path):
            closed.append(handles[-1].closed)
            remove(path)
        with tempfile.TemporaryDirectory() as directory, patch.object(self.module.urllib.request,'build_opener') as build, \
                patch.object(self.module,'open_private',open_and_keep), patch.object(self.module.os,'unlink',windows_like_unlink):
            build.return_value.open.side_effect = OSError('down')
            with self.assertRaises(ValueError):
                self.module.download(self.parse({'url':URL}), Path(directory)/'out')
        self.assertEqual(closed,[True])

    def test_missing_log_code_is_matched_in_any_case(self):
        error = self.module.FetchError(404,'EXECUTION_LOG_NOT_FOUND',reason='status')
        self.assertIn('There is no log', self.module.meaning(error,'/api/v2/logproxy/view'))

    def test_short_body_is_not_success_and_leaves_no_file(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(self.module.urllib.request,'build_opener') as build:
            response = Response(b'half')
            response.headers = {'Content-Length':'100'}
            build.return_value.open.return_value = response
            output = Path(directory)/'out'
            with self.assertRaises(self.module.FetchError) as error:
                self.module.download(self.parse({'url':URL}), output)
            self.assertEqual(error.exception.reason,'cut_off')
            self.assertFalse(output.exists())

    def test_download_streams_into_private_file(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(self.module.urllib.request,'build_opener') as build:
            build.return_value.open.return_value = Response(b'x'*200000)
            output = Path(directory)/'out'
            self.assertEqual(self.module.download(self.parse({'url':URL}), output), 200000)
            self.assertEqual(output.stat().st_mode & 0o777,0o600)
            self.assertEqual(build.return_value.open.call_args.kwargs['timeout'], 120)

    def test_limits(self):
        self.assertEqual((self.module.MAX_BYTES,self.module.IDLE_SECONDS,self.module.TOTAL_SECONDS),(500*1024*1024,120,1800))


if __name__ == '__main__':
    unittest.main()
