"""Subscription-only CC Switch transport; does not start or reconfigure the relay."""
from __future__ import annotations

import json
import time

import httpx

from src.images.ccswitch_images import CCSwitchImageError, _http_error, _subscription_state, connection_settings
from .security import PlatformError


def _read_response(response, *, deadline, budget, expected_stream=False):
    content_type = response.headers.get('content-type', '')
    streaming = 'text/event-stream' in content_type or (expected_stream and not content_type)
    pending, data_lines = bytearray(), []
    for chunk in response.iter_bytes():
        if time.monotonic() > deadline:
            raise PlatformError('MODEL_TIMEOUT', '订阅接口超过单次超时；未自动重发', retryable=True)
        budget['remaining'] -= len(chunk)
        if budget['remaining'] < 0:
            raise PlatformError('RESPONSE_TOO_LARGE', '订阅响应超过读取上限，已停止')
        pending.extend(chunk)
        if not streaming:
            continue
        while b'\n' in pending:
            line, _, rest = pending.partition(b'\n')
            pending = bytearray(rest)
            line = line.rstrip(b'\r')
            if line.startswith(b'data:'):
                data_lines.append(line[5:].lstrip())
            elif not line and data_lines:
                payload = b'\n'.join(data_lines)
                data_lines.clear()
                if payload == b'[DONE]':
                    raise PlatformError('OUTPUT_INCOMPLETE', '订阅流缺少完成事件，未当作成功结果')
                event = json.loads(payload)
                kind = event.get('type')
                if kind == 'response.completed':
                    return event['response']
                if kind in {'error', 'response.failed', 'response.incomplete'}:
                    raise PlatformError('OUTPUT_INCOMPLETE', '订阅模型未完成输出；未自动重发或切换付费 API')
    if streaming:
        raise PlatformError('OUTPUT_INCOMPLETE', '订阅流已断开但没有完成事件；未自动重发')
    return json.loads(pending)


def request(connection, path, *, method='POST', body=None, query=None, timeout=60,
            byte_budget=None, transport=None):
    try:
        route = _subscription_state()
        if (connection['base_url'].rstrip('/') != route.base_url + '/v1'
                or connection['network'] != 'local' or connection['auth_mode'] != 'none'
                or connection.get('credential_ref') or connection.get('billing') != 'subscription'
                or str((body or {}).get('model', '')).startswith('ccs-')
                or (method, path) not in {('POST', 'responses'), ('GET', 'models')}):
            raise PlatformError('CCSWITCH_SUBSCRIPTION_ROUTE_REQUIRED',
                                '订阅连接只允许已核验的本机官方路由，不接受 API Key 或其他端点')
        budget = byte_budget if byte_budget is not None else {'remaining': 4 * 1024 * 1024}
        if method == 'GET':
            query = dict(query or {})
            if not query.get('client_version'):
                cache_path = connection_settings()[2] / 'models_cache.json'
                try:
                    version = json.loads(cache_path.read_text(encoding='utf-8-sig')).get('client_version')
                except (OSError, ValueError):
                    version = None
                if not isinstance(version, str) or not version or len(version) > 80:
                    raise PlatformError('CATALOG_VERSION_UNKNOWN', '缺少本机 Codex 模型目录版本；可手动添加原生模型 ID')
                query['client_version'] = version
        deadline = time.monotonic() + timeout
        headers = {**route.headers, 'Accept': 'text/event-stream' if method == 'POST' else 'application/json'}
        with httpx.Client(trust_env=False, follow_redirects=False, transport=transport,
                          timeout=httpx.Timeout(max(.01, timeout), connect=min(5, timeout))) as client:
            with client.stream(method, route.base_url + '/v1/' + path, headers=headers,
                               json=body, params=query) as response:
                if response.status_code != 200:
                    error = bytearray()
                    for chunk in response.iter_bytes():
                        error.extend(chunk[:max(0, 16384 - len(error))])
                        if len(error) >= 16384 or time.monotonic() > deadline:
                            break
                    raise _http_error(response.status_code, error, route.headers)
                result = _read_response(response, deadline=deadline, budget=budget,
                                        expected_stream=bool((body or {}).get('stream')))
        if _subscription_state().proof != route.proof:
            raise PlatformError('CCSWITCH_ROUTE_CHANGED', '请求期间订阅路由发生变化，已停止')
        return result
    except CCSwitchImageError as exc:
        raise PlatformError(exc.code, str(exc)) from None
    except httpx.TimeoutException:
        raise PlatformError('MODEL_TIMEOUT', '订阅接口超时；未自动重发', retryable=True) from None
    except httpx.RequestError:
        raise PlatformError('CONNECTION_FAILED', 'CC Switch 订阅连接失败；未切换其他服务', retryable=True) from None
    except (ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, PlatformError):
            raise
        raise PlatformError('OUTPUT_INVALID', '订阅接口响应格式发生变化，请检查 CC Switch 兼容性') from None
