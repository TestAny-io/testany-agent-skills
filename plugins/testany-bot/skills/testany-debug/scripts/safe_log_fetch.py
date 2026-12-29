#!/usr/bin/env python3
"""Validate one-time Testany log and artifact GETs; fetching is explicit and never uses a shell."""
import argparse
import http.client
import json
import os
import re
import shlex
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Exact paths only. The internal view path stays for environments that still run the previous MCP release.
ALLOWED_PATHS = ('/api/v2/logproxy/view', '/api/v2/logproxy/artifacts', '/api/v2/logproxy/internal/view')
# Hosts are recognised by shape, so no environment is named here. The caller's --expected-host is the real
# gate: its environment label must come from the portal address the user normally opens, never from the response.
_LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
_UUID = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
HOST_RE = re.compile(r'(?:%s\.tr\.testany\.(?:io|com\.cn)|%s\.tr\.%s\.testany\.com\.cn)\Z' % (_LABEL, _UUID, _LABEL))
MAX_BYTES = 500*1024*1024
IDLE_SECONDS = 120
TOTAL_SECONDS = 1800
OFFLINE_RE = re.compile(r'The runtime you selected[^"\\\x00-\x1f\x7f]{0,300}')
CODE_RE = re.compile(r'[A-Za-z0-9_.-]{1,64}\Z')
HEADER_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
TRANSPORT_HEADERS = {'host','connection','proxy-authorization','proxy-connection','content-length','transfer-encoding','upgrade','te','trailer','expect','range','accept-encoding'}


def validate_url(url, expected_host):
    if not isinstance(expected_host, str) or not HOST_RE.fullmatch(expected_host):
        raise ValueError('expected host must be a verified Testany runtime log host')
    if not isinstance(url, str) or len(url) > 32768 or re.search(r'[\x00-\x20\x7f\\]', url):
        raise ValueError('invalid log URL')
    try:
        parts = urllib.parse.urlsplit(url)
        valid = (parts.scheme == 'https' and parts.hostname == expected_host
                 and parts.netloc in (expected_host, expected_host + ':443')
                 and parts.port in (None,443) and not parts.username and not parts.password
                 and parts.path in ALLOWED_PATHS and not parts.fragment and '#' not in url)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError('log URL does not match the authorized HTTPS host and path')
    return url


def validate_headers(headers):
    if not isinstance(headers, dict) or len(headers) > 32:
        raise ValueError('headers must be a small object')
    seen = set()
    for key,value in headers.items():
        if not isinstance(key,str) or not HEADER_RE.fullmatch(key) or key.lower() in TRANSPORT_HEADERS or key.lower() in seen:
            raise ValueError('unsupported or duplicate header')
        if not isinstance(value,str) or len(value) > 16384 or re.search(r'[\x00-\x1f\x7f]',value):
            raise ValueError('invalid header value')
        try:
            value.encode('latin-1')
        except UnicodeEncodeError:
            raise ValueError('header value must be HTTP encodable') from None
        seen.add(key.lower())
    return dict(headers)


def parse_curl(command):
    if not isinstance(command,str) or len(command) > 65536:
        raise ValueError('invalid curl data')
    command = command.replace('\\\r\n',' ').replace('\\\n',' ')
    if re.search(r'[\x00-\x08\x0a-\x1f\x7f$`]',command):
        raise ValueError('shell expansion or control characters are not allowed')
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|<>()')
        lexer.whitespace_split = True
        lexer.commenters = ''
        tokens = list(lexer)
    except ValueError:
        raise ValueError('invalid curl quoting') from None
    if not tokens or tokens.pop(0) not in ('curl','/usr/bin/curl'):
        raise ValueError('only curl GET data is supported')
    urls, headers = [], {}
    method_seen = False
    i = 0
    while i < len(tokens):
        token = tokens[i]
        i += 1
        if token in ('--silent','--show-error','--fail') or re.fullmatch(r'-[sSf]+',token):
            continue
        option, separator, attached = token.partition('=')
        if option in ('--url','--header','--request','-H','-X'):
            if separator:
                if not option.startswith('--'):
                    raise ValueError('unsupported curl option')
                value = attached
            else:
                if i == len(tokens):
                    raise ValueError('missing curl option value')
                value = tokens[i]
                i += 1
            if option in ('--url',):
                urls.append(value)
            elif option in ('--request','-X'):
                if value != 'GET' or method_seen:
                    raise ValueError('only one GET method is allowed')
                method_seen = True
            else:
                name, colon, value = value.partition(':')
                if not colon or any(k.lower() == name.lower() for k in headers):
                    raise ValueError('invalid or duplicate curl header')
                headers[name] = value.lstrip(' ')
        elif token.startswith('https://'):
            urls.append(token)
        else:
            raise ValueError('unsupported curl option or extra command')
    if len(urls) != 1:
        raise ValueError('exactly one log URL is required')
    return {'url':urls[0],'headers':validate_headers(headers)}


def parse_payload(payload, expected_host):
    if not isinstance(payload,dict) or payload.get('method','GET') != 'GET':
        raise ValueError('expected a signed GET payload object')
    urls = [payload[k] for k in ('url','logUrl') if k in payload]
    if urls and any(url != urls[0] for url in urls):
        raise ValueError('conflicting URL fields')
    # With structured url and headers the curl text is neither needed nor read.
    if 'curlCommand' in payload and not (urls and 'headers' in payload):
        request = parse_curl(payload['curlCommand'])
        if urls and request['url'] != urls[0]:
            raise ValueError('conflicting URL sources')
        if 'headers' in payload:
            supplied = validate_headers(payload['headers'])
            if {k.lower():v for k,v in supplied.items()} != {k.lower():v for k,v in request['headers'].items()}:
                raise ValueError('conflicting header sources')
    elif urls:
        request = {'url':urls[0],'headers':validate_headers(payload.get('headers',{}))}
    else:
        raise ValueError('no structured URL or supported curl data')
    validate_url(request['url'],expected_host)
    return request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class FetchError(ValueError):
    """A fetch that did not produce the file. Carries only values that are safe to print."""
    def __init__(self, status=0, error_code=None, message=None, seconds=0, reason='unreachable'):
        super().__init__('log download unavailable, refused or exceeded limits; no redirect followed')
        self.status, self.error_code, self.message, self.seconds, self.reason = status, error_code, message, seconds, reason


def describe_error(response):
    """Error code and the runtime-offline sentence from an error body; nothing else is kept."""
    try:
        text = response.read(4096).decode('utf-8', 'replace')
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        return None, None
    code = None
    try:
        body = json.loads(text)
        for key in ('code', 'error_code'):
            value = body.get(key) if isinstance(body, dict) else None
            if isinstance(value, str) and CODE_RE.fullmatch(value):
                code = value
    except ValueError:
        pass
    offline = OFFLINE_RE.search(text)
    return code, offline.group(0) if offline else None


def fetch_bytes(request, max_bytes=MAX_BYTES, timeout=IDLE_SECONDS, budget=TOTAL_SECONDS, sink=None):
    """Return the body, or stream it into sink and return the number of bytes written."""
    if not 0 < max_bytes <= MAX_BYTES or not 0 < timeout <= IDLE_SECONDS or not 0 < budget <= TOTAL_SECONDS:
        raise ValueError('invalid download limits')
    # No environment proxies, custom CA policy, automatic redirects or curl config.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
                                        urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    started = time.monotonic()
    status = 0

    def failure(reason, error_code=None, message=None):
        return FetchError(status, error_code, message, round(time.monotonic() - started), reason)

    try:
        req = urllib.request.Request(request['url'],headers=request['headers'],method='GET')
        with opener.open(req,timeout=min(timeout,budget)) as response:
            status = response.status
            if status != 200:
                raise failure('status', *describe_error(response))
            encoding = response.headers.get('Content-Encoding','identity')
            if encoding.lower() not in ('','identity'):
                raise failure('encoding')
            declared = response.headers.get('Content-Length')
            chunks, size = [], 0
            while True:
                if time.monotonic() - started >= budget:
                    raise failure('limit')
                chunk = response.read1(min(65536,max_bytes-size+1))
                if time.monotonic() - started >= budget:
                    raise failure('limit')
                if not chunk:
                    if declared is not None and declared.isdigit() and size != int(declared):
                        raise failure('cut_off')
                    return b''.join(chunks) if sink is None else size
                size += len(chunk)
                if size > max_bytes:
                    raise failure('limit')
                if sink is None:
                    chunks.append(chunk)
                else:
                    sink.write(chunk)
    except FetchError:
        raise
    except urllib.error.HTTPError as error:
        status = error.code
        # Network exceptions may contain signed URLs; never interpolate them.
        raise failure('status', *describe_error(error)) from None
    except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError):
        raise failure('cut_off' if status == 200 else 'unreachable') from None


def meaning(error, path):
    """The same guidance the MCP notes give, so users hear one story."""
    artifacts = path.endswith('/artifacts')
    if error.reason == 'cut_off':
        return 'The download was cut off. Call the MCP tool again once; if it is cut off again, use the portal.'
    if error.reason == 'limit':
        return 'The file is larger or slower than this reader allows. Use the portal.'
    if error.status == 0:
        return "This computer can't reach the runtime. Don't retry, don't say that there is nothing. Use the portal."
    if error.status == 401:
        if artifacts and error.seconds >= 60:
            return 'The file is too slow to fetch. Do not call the tool again. Use the portal, which may fail too.'
        return 'The request expired or was already used. Call the MCP tool again, only once; otherwise use the portal.'
    if error.status == 404 and artifacts:
        return "There may be no artifacts, or they couldn't be found. Ask the user to check in the portal."
    if error.status == 404 and (error.error_code or '').lower() == 'execution_log_not_found':
        return 'There is no log for this case. It may have expired or was never produced.'
    if error.status == 503 and error.message:
        return "The runtime is offline. Wait a few minutes, then call the MCP tool again once. Don't resend this request."
    return "Tell the user the status, don't retry, and use the portal."


def save_private(path, data):
    with open_private(path) as output:
        output.write(data)


def open_private(path):
    """A new file readable only by the owner; existing files and links are refused."""
    descriptor = os.open(path,os.O_WRONLY | os.O_CREAT | os.O_EXCL,0o600)
    return os.fdopen(descriptor,'wb')


def download(request, path):
    """Stream into a new private file; a failed download leaves nothing behind."""
    output = open_private(path)
    try:
        with output:
            return fetch_bytes(request, sink=output)
    except BaseException:
        # Closed first: Windows cannot delete an open file.
        os.unlink(path)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--payload',default='-',help='trusted local response file, or stdin')
    parser.add_argument('--expected-host',required=True,help='derive from the authorized runtime, never from curl data alone')
    parser.add_argument('--fetch',action='store_true',help='perform the authorized GET; default is validation only')
    parser.add_argument('--output',help='new local file, required with --fetch')
    args = parser.parse_args()
    try:
        if bool(args.output) != args.fetch:
            raise ValueError('--fetch and --output must be used together')
        if args.payload == '-':
            raw = sys.stdin.read(65537)
        else:
            with open(args.payload,encoding='utf-8') as source:
                raw = source.read(65537)
        if len(raw) > 65536:
            raise ValueError('payload too large')
        request = parse_payload(json.loads(raw),args.expected_host)
        path = urllib.parse.urlsplit(request['url']).path
        result = {'validated':True,'fetched':False,'host':args.expected_host,'path':path,'header_names':list(request['headers'])}
        if args.fetch:
            started = time.monotonic()
            try:
                size = download(request, args.output)
            except FetchError as error:
                result.update(status=error.status, error_code=error.error_code, message=error.message,
                              seconds=error.seconds, meaning=meaning(error, path))
                print(json.dumps(result), file=sys.stderr)
                return 3
            result.update(fetched=True,bytes=size,seconds=round(time.monotonic() - started))
        print(json.dumps(result))
    except (ValueError,OSError,UnicodeError):
        print(json.dumps({'validated':False,'fetched':False,'error':'request refused or log unavailable; do not execute the original command'}),file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
