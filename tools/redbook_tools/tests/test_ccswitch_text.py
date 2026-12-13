import json
import sqlite3
import time

import httpx
import pytest

from src.model_platforms import PlatformStore, PlatformError, RuntimeClient
from src.model_platforms.runtime import encode, decode
from test_ccswitch_images import configured


@pytest.fixture
def platform(configured, tmp_path):
    (configured[1] / 'models_cache.json').write_text(json.dumps({'client_version': '0.171.0'}))
    store = PlatformStore(tmp_path / 'platforms', namespace='agent')
    conn = store.add_connection({'name': 'CC Switch subscription', 'adapter': 'ccswitch_responses',
        'base_url': 'http://127.0.0.1:15721/v1', 'network': 'local', 'auth_mode': 'none', 'billing': 'subscription'})
    model = store.add_model({'connection_id': conn['connection_id'], 'upstream_model_id': 'gpt-6-luna',
                            'enabled': True}, store.state()['revision'])
    store.authorize(conn['connection_id'], {'roles': ['agent', 'writer'], 'risk_accepted': True,
        'max_requests': 20, 'expires_at': time.time() + 3600}, store.state()['revision'])
    return store, conn, model['model_ref']


def completed(text='OK', calls=None):
    return {'status': 'completed', 'id': 'fixture', 'usage': {'input_tokens': 2},
            'output': calls or [{'type': 'message', 'content': [{'type': 'output_text', 'text': text}]}]}


class Fragmented(httpx.SyncByteStream):
    def __init__(self, data):
        self.data = data

    def __iter__(self):
        for i in range(0, len(self.data), 7):
            yield self.data[i:i + 7]


def sse(result):
    payload = ': keepalive\r\n\r\ndata: ' + json.dumps({'type': 'response.completed', 'response': result}, ensure_ascii=False) + '\r\n\r\n'
    return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=Fragmented(payload.encode()))


def test_agent_luna_does_not_consume_the_local_request_limit(platform):
    store, conn, ref = platform
    snapshot = store.resolve('writer', ref, require_verified=False)
    auth = snapshot['authorization']
    usage = store.directory / 'usage.json'
    limit = {auth['id']: auth['max_requests']}
    usage.write_text(json.dumps(limit), encoding='utf-8')
    client = RuntimeClient(store, transport=httpx.MockTransport(lambda _: sse(completed())))

    for role in ('agent', 'writer'):
        assert client.call(store.resolve(role, ref, require_verified=False), [
            {'role': 'user', 'content': 'hello'}]).text == 'OK'
    assert json.loads(usage.read_text(encoding='utf-8')) == limit
    assert store.catalog_rows()['models'][0]['request_limit_exempt'] is True

    other = store.add_model({'connection_id': conn['connection_id'], 'upstream_model_id': 'other-model',
                             'enabled': True}, store.state()['revision'])
    workflow = PlatformStore(store.directory, namespace='workflow')
    for owner, model in ((store, other['model_ref']), (workflow, ref)):
        with pytest.raises(PlatformError, match='REQUEST_BUDGET_EXHAUSTED'):
            owner.consume(owner.resolve('writer', model, require_verified=False))


def test_agent_luna_still_requires_current_role_authorization(platform):
    store, conn, ref = platform
    snapshot = store.resolve('writer', ref, require_verified=False)
    store.authorize(conn['connection_id'], {'roles': ['agent'], 'risk_accepted': True,
        'max_requests': 1, 'expires_at': time.time() + 3600}, store.state()['revision'])
    with pytest.raises(PlatformError, match='BILLING_NOT_AUTHORIZED'):
        store.consume(snapshot)


def test_subscription_wire_contract_and_split_unicode_stream(platform):
    store, _, ref = platform
    snapshot = store.resolve('writer', ref, require_verified=False)
    seen = []
    def respond(request):
        seen.append(request)
        assert request.headers['Authorization'] == 'Bearer live-oauth-token'
        assert request.url == 'http://127.0.0.1:15721/v1/responses'
        body = json.loads(request.content)
        assert body['instructions'] == 'concise'
        assert body['input'] == [{'role': 'user', 'content': 'hello'}]
        assert body['stream'] and not body['store']
        assert 'max_output_tokens' not in body
        assert 'temperature' not in body
        return sse(completed('\u4f60\u597d'))
    result = RuntimeClient(store, transport=httpx.MockTransport(respond)).call(snapshot,
        [{'role': 'system', 'content': 'concise'}, {'role': 'user', 'content': 'hello'}])
    assert result.text == '\u4f60\u597d' and len(seen) == 1


def test_tool_round_trip_and_persisted_bindings(platform):
    store, _, ref = platform
    seen = []
    def respond(request):
        body = json.loads(request.content)
        seen.append(body)
        if len(seen) == 1:
            assert body['tools'][0]['name'] == 'echo'
            return sse(completed(calls=[{'type': 'function_call', 'call_id': 'c1', 'name': 'echo',
                                         'arguments': '{"value":"ping"}'}]))
        assert {'type': 'function_call_output', 'call_id': 'c1', 'output': 'ping'} in body['input']
        return sse(completed('ping'))
    client = RuntimeClient(store, transport=httpx.MockTransport(respond))
    store.check(ref, 'tools', client)
    store.bind({'writer': ref}, store.state()['revision'])
    assert PlatformStore(store.directory, namespace='agent').resolve('writer')['model_ref'] == ref
    assert len(seen) == 2


def test_catalog_uses_codex_model_shape(platform):
    store, conn, _ = platform
    client = RuntimeClient(store, transport=httpx.MockTransport(lambda _: httpx.Response(200, json={
        'models': [{'slug': 'gpt-6-luna'}]})))
    assert client.catalog(conn) == {'ids': ['gpt-6-luna'], 'complete': True}


def test_streaming_proxy_without_content_type(platform):
    store, _, ref = platform
    def respond(_):
        response = sse(completed())
        del response.headers['content-type']
        return response
    result = RuntimeClient(store, transport=httpx.MockTransport(respond)).call(
        store.resolve('writer', ref, require_verified=False), [{'role': 'user', 'content': 'hello'}])
    assert result.text == 'OK'


def test_stack_model_cannot_route_to_another_provider(platform):
    store, conn, _ = platform
    client = RuntimeClient(store, transport=httpx.MockTransport(lambda _: pytest.fail('must not send')))
    with pytest.raises(PlatformError, match='SUBSCRIPTION_ROUTE_REQUIRED'):
        client._request(conn, 'responses', body={'model': 'ccs-paid/model'})


@pytest.mark.parametrize('change', [
    {'base_url': 'https://api.openai.com/v1'}, {'auth_mode': 'bearer'},
    {'credential_ref': 'env:KEY'}, {'network': 'public'}, {'billing': 'payg'},
    {'paths': {'generate': 'other'}},
])
def test_wrong_auth_or_destination_never_receives_credentials(platform, change):
    store, _, ref = platform
    snapshot = store.resolve('writer', ref, require_verified=False)
    snapshot.update(change)
    path, body = encode(snapshot, [{'role': 'user', 'content': 'test'}], 100)
    client = RuntimeClient(store, transport=httpx.MockTransport(lambda _: pytest.fail('must not send')))
    with pytest.raises(PlatformError, match='SUBSCRIPTION_ROUTE_REQUIRED'):
        client._request(snapshot, path, body=body)


@pytest.mark.parametrize('event', ['response.failed', 'response.incomplete', 'error', 'response.created'])
def test_incomplete_stream_never_replays_or_uses_paid_api(platform, event):
    store, _, ref = platform
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200, text='data: ' + json.dumps({'type': event}) + '\n\n',
                              headers={'content-type': 'text/event-stream'})
    with pytest.raises(PlatformError, match='OUTPUT_INCOMPLETE'):
        RuntimeClient(store, transport=httpx.MockTransport(respond)).call(
            store.resolve('writer', ref, require_verified=False), [{'role': 'user', 'content': 'hello'}])
    assert len(calls) == 1


def test_route_change_is_detected_and_errors_are_redacted(platform, configured):
    store, _, ref = platform
    def respond(_):
        with sqlite3.connect(configured[0]) as db:
            db.execute('UPDATE proxy_config SET auto_failover_enabled=1')
        return sse(completed())
    with pytest.raises(PlatformError, match='ROUTE_UNVERIFIED'):
        RuntimeClient(store, transport=httpx.MockTransport(respond)).call(
            store.resolve('writer', ref, require_verified=False), [{'role': 'user', 'content': 'hello'}])


def test_upstream_auth_error_does_not_expose_token(platform):
    store, _, ref = platform
    client = RuntimeClient(store, transport=httpx.MockTransport(lambda _: httpx.Response(401,
        json={'error': {'message': 'expired live-oauth-token live-account'}})))
    with pytest.raises(PlatformError, match='CCSWITCH_AUTH_FAILED') as error:
        client.call(store.resolve('writer', ref, require_verified=False), [{'role': 'user', 'content': 'hello'}])
    assert 'live-oauth-token' not in str(error.value) and 'live-account' not in str(error.value)


def test_response_size_limit(platform):
    store, conn, _ = platform
    client = RuntimeClient(store, transport=httpx.MockTransport(lambda _: sse(completed('x' * 100))))
    with pytest.raises(PlatformError, match='RESPONSE_TOO_LARGE'):
        client._request(conn, 'responses', body={}, byte_budget={'remaining': 20})
