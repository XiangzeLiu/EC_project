from __future__ import annotations

"""WebSocket server used for long-lived Client connections."""

import asyncio
import json
import logging
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from typing import Any, Callable

from fastapi import WebSocket, WebSocketDisconnect

from ..config import state
from ..services.https_client import urlopen
log = logging.getLogger("trader_server.ws_server")

_connections: dict[WebSocket, dict[str, Any]] = {}
_send_locks: dict[WebSocket, asyncio.Lock] = {}
_WS_HEARTBEAT_TIMEOUT = 90
_FORCE_DISCONNECT_CODE = 4008
_AUTH_RECHECK_INTERVAL = 15.0
_TRANSIENT_AUTH_ERRORS = {"verify_failed"}
_RELEASE_GRACE_SECONDS = 5.0
_RELEASE_RETRY_DELAYS = (0.0, 1.0, 2.0)
_pending_release_tasks: dict[str, tuple[str, str, asyncio.Task]] = {}


def secrets_token(n: int = 16) -> str:
    import secrets

    return secrets.token_hex(n)


def _owner_connection_count(username: str, server_id: str) -> int:
    owner = ((username or '').strip(), (server_id or '').strip())
    return sum(
        1
        for meta in _connections.values()
        if ((meta.get('username') or '').strip(), (meta.get('server_id') or '').strip()) == owner
    )


def _pop_connection(ws: WebSocket) -> dict[str, Any]:
    conn = _connections.pop(ws, {})
    _send_locks.pop(ws, None)
    state.ws_clients = [client for client in state.ws_clients if client != ws]
    auth_task = conn.get('auth_recheck_task')
    if auth_task and auth_task is not asyncio.current_task() and not auth_task.done():
        auth_task.cancel()
    return conn


def _cleanup_connection_artifacts(conn: dict[str, Any]) -> None:
    sid = conn.get('session_id', '')
    username = conn.get('username', '')
    server_id = conn.get('server_id', state.server_id)

    owner_disconnected = bool(
        username
        and server_id
        and _owner_connection_count(username, server_id) == 0
    )
    if owner_disconnected:
        if conn.get('token_type', 'client') == 'client' and conn.get('client_token'):
            try:
                connection_id = str(conn.get('connection_id') or '')
                task = asyncio.get_running_loop().create_task(
                    _release_after_disconnect_grace(conn)
                )
                _pending_release_tasks[connection_id] = (username, server_id, task)
            except RuntimeError:
                pass

    if sid:
        from ..services.message_log import on_disconnect
        from ..services.quote_provider import cleanup_session

        cleanup_session(sid)
        on_disconnect(sid)

def _cancel_pending_releases(username: str, server_id: str) -> None:
    for connection_id, (pending_user, pending_server, task) in list(_pending_release_tasks.items()):
        if pending_user == username and pending_server == server_id:
            if not task.done():
                task.cancel()
            _pending_release_tasks.pop(connection_id, None)


async def _release_after_disconnect_grace(conn: dict[str, Any]) -> None:
    connection_id = str(conn.get('connection_id') or '')
    username = str(conn.get('username') or '')
    server_id = str(conn.get('server_id') or state.server_id)
    try:
        await asyncio.sleep(_RELEASE_GRACE_SECONDS)
        if _owner_connection_count(username, server_id) > 0:
            return
        await _notify_sm_connection_closed(conn)
    except asyncio.CancelledError:
        log.debug(
            'Cancelled pending occupation release after reconnect: node=%s user=%s',
            server_id,
            username,
        )
    finally:
        _pending_release_tasks.pop(connection_id, None)


async def _notify_sm_connection_closed(conn: dict[str, Any]) -> bool:
    if not state.manager_url or not state.token:
        return False
    url = f"{state.manager_url.rstrip('/')}/nodes/release-occupation"
    body = json.dumps({
        'server_id': str(conn.get('server_id') or state.server_id),
        'username': str(conn.get('username') or ''),
        'client_token': str(conn.get('client_token') or ''),
        'connection_id': str(conn.get('connection_id') or ''),
    }).encode('utf-8')
    req = urllib.request.Request(url, data=body, method='POST')
    req.add_header('Content-Type', 'application/json')
    req.add_header('Authorization', f'Bearer {state.token}')

    def release_request() -> dict[str, Any]:
        with urlopen(req, timeout=8) as resp:
            return json.loads(resp.read().decode('utf-8'))

    for attempt, delay in enumerate(_RELEASE_RETRY_DELAYS, start=1):
        if delay:
            await asyncio.sleep(delay)
        if _owner_connection_count(
            str(conn.get('username') or ''),
            str(conn.get('server_id') or state.server_id),
        ) > 0:
            return False
        try:
            result = await asyncio.to_thread(release_request)
            if result.get('released'):
                log.info(
                    'Released SM occupation after WS close: node=%s user=%s connection=%s',
                    conn.get('server_id', state.server_id),
                    conn.get('username', ''),
                    conn.get('connection_id', ''),
                )
                return True
            if result.get('reason') == 'occupation_changed':
                return False
        except Exception as exc:
            log.warning(
                'Failed to release SM occupation after WS close (%s/%s): %s',
                attempt,
                len(_RELEASE_RETRY_DELAYS),
                exc,
            )
    return False


async def handle_client_connection(ws: WebSocket):
    await ws.accept()
    _send_locks[ws] = asyncio.Lock()
    session_id = f"sess_{secrets_token(8)}"
    connected_at = time.time()
    client_host = getattr(ws.client, 'host', '?')
    client_port = getattr(ws.client, 'port', '?')
    log.info("[%s] WS connected from %s:%s", session_id, client_host, client_port)

    try:
        auth_msg = await asyncio.wait_for(ws.receive_text(), timeout=30.0)
        try:
            msg = json.loads(auth_msg)
        except json.JSONDecodeError:
            await _send_error(ws, 'INVALID_FORMAT', 'JSON payload required')
            await ws.close(code=4001)
            return

        if msg.get('type') != 'CONNECT':
            await _send_error(ws, 'AUTH_REQUIRED', 'First message must be CONNECT')
            await ws.close(code=4002)
            return

        first_payload = msg.get('payload', {}) if isinstance(msg.get('payload', {}), dict) else {}
        trace_id = str(first_payload.get('trace_id') or f"trc_{uuid.uuid4().hex[:16]}")
        client_token = first_payload.get('token', '')
        requested_server_id = str(first_payload.get('server_id') or '').strip()
        connection_id = str(first_payload.get('connection_id') or '').strip()
        if len(connection_id) > 128:
            await _send_error(ws, 'INVALID_CONNECTION_ID', 'connection_id is too long', trace_id=trace_id)
            await ws.close(code=4001)
            return
        auth_ctx = await _validate_client_token(
            client_token,
            requested_server_id,
            connection_id=connection_id,
        )

        if not auth_ctx.get('valid'):
            from ..services.message_log import on_auth

            on_auth(session_id, False, auth_ctx.get('reason', 'invalid_token'), trace_id=trace_id)
            await _send_error(
                ws,
                'TOKEN_INVALID',
                '交易服务鉴权失败',
                trace_id=trace_id,
            )
            await ws.close(code=4003)
            log.warning("[%s] Auth failed: %s", session_id, auth_ctx.get('reason', 'invalid_token'))
            return

        if not auth_ctx.get('allowed', True):
            from ..services.message_log import on_auth

            on_auth(session_id, False, auth_ctx.get('reason', 'access_denied'), trace_id=trace_id)
            await _send_error(ws, 'ACCESS_DENIED', 'Client token is not allowed for this node', trace_id=trace_id)
            await ws.close(code=4004)
            log.warning("[%s] Auth denied: %s", session_id, auth_ctx.get('reason', 'access_denied'))
            return

        username = str(auth_ctx.get('username') or '')
        server_id = str(auth_ctx.get('server_id') or state.server_id)
        _connections[ws] = {
            'session_id': session_id,
            'connected_at': connected_at,
            'auth': True,
            'last_pong': time.time(),
            'username': username,
            'server_id': server_id,
            'trader_id': auth_ctx.get('trader_id'),
            'trader_since': auth_ctx.get('trader_since'),
            'client_token': client_token,
            'connection_id': connection_id or session_id,
            'last_auth_check': time.time(),
            'token_type': auth_ctx.get('token_type', 'client'),
            'auth_recheck_task': None,
        }
        state.ws_clients.append(ws)
        _cancel_pending_releases(username, server_id)
        await _replace_existing_node_connections(ws, username, server_id)
        from ..services.config_sync import get_client_trading_status
        broker_detail = get_client_trading_status()

        from ..services.message_log import on_auth, on_connect

        on_connect(session_id, f"{client_host}:{client_port}", trace_id=trace_id)
        on_auth(session_id, True, trace_id=trace_id)

        ack = {
            'type': 'CONNECT_ACK',
            'id': f'ack_{connection_id or session_id}',
            'timestamp': int(time.time() * 1000),
            'payload': {
                'status': 'SUCCESS',
                'broker_detail': broker_detail,
                'heartbeat_interval': 30,
                'trace_id': trace_id,
            },
        }
        await _send_json_locked(ws, ack)
        if ws in _connections and _connections[ws].get('token_type') == 'client':
            _connections[ws]['auth_recheck_task'] = asyncio.create_task(
                _auth_recheck_loop(ws),
                name=f"client-auth-recheck-{session_id}",
            )
        log.info("[%s] Auth OK, connection established", session_id)

        while True:
            try:
                raw = await asyncio.wait_for(ws.receive_text(), timeout=_WS_HEARTBEAT_TIMEOUT)
            except asyncio.TimeoutError:
                log.warning("[%s] Heartbeat timeout (%ss)", session_id, _WS_HEARTBEAT_TIMEOUT)
                break

            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await _send_error(ws, 'INVALID_FORMAT', 'Malformed JSON payload')
                continue

            msg_type = msg.get('type', '')
            if msg_type == 'PING':
                if ws in _connections:
                    _connections[ws]['last_pong'] = time.time()
                await _send_pong(ws, msg.get('id', ''))
                continue

            payload = msg.get('payload', {}) if isinstance(msg.get('payload', {}), dict) else {}
            msg_trace_id = str(payload.get('trace_id') or f"trc_{uuid.uuid4().hex[:16]}")
            conn_snapshot = dict(_connections.get(ws, {}))
            asyncio.create_task(_route_and_send(ws, msg_type, msg, session_id, msg_trace_id, conn_snapshot))

    except WebSocketDisconnect:
        log.info("[%s] WS disconnected by client", session_id)
    except Exception as exc:
        log.error("[%s] WS error: %s", session_id, exc, exc_info=True)
    finally:
        conn = _pop_connection(ws)
        log.info("[%s] Connection cleaned up (remaining connections: %s)", session_id, len(_connections))
        _cleanup_connection_artifacts(conn)


async def _send_json_locked(ws: WebSocket, payload: dict[str, Any]) -> bool:
    lock = _send_locks.get(ws)
    try:
        if lock:
            async with lock:
                await ws.send_json(payload)
        else:
            await ws.send_json(payload)
        return True
    except Exception:
        return False


async def _send_pong(ws: WebSocket, ping_id: str) -> bool:
    """Send the ordinary application heartbeat response."""
    lock = _send_locks.get(ws)
    try:
        if lock:
            async with lock:
                await ws.send_json({
                    'type': 'PONG',
                    'id': ping_id,
                    'timestamp': int(time.time() * 1000),
                    'payload': {},
                })
        else:
            await ws.send_json({
                'type': 'PONG',
                'id': ping_id,
                'timestamp': int(time.time() * 1000),
                'payload': {},
            })
        return True
    except Exception:
        return False


async def _send_text_locked(ws: WebSocket, text: str) -> bool:
    lock = _send_locks.get(ws)
    try:
        if lock:
            async with lock:
                await ws.send_text(text)
        else:
            await ws.send_text(text)
        return True
    except Exception:
        return False



async def _route_and_send(
    ws: WebSocket,
    msg_type: str,
    msg: dict[str, Any],
    session_id: str,
    trace_id: str,
    conn: dict[str, Any],
) -> None:
    response = await _route_message(msg_type, msg, session_id, trace_id, conn)
    if response:
        await _send_json_locked(ws, response)


async def _validate_client_token(
    token: str,
    server_id: str = '',
    recheck_username: str = '',
    connection_id: str = '',
) -> dict[str, Any]:
    if not token:
        return {'valid': False, 'reason': 'missing_token'}
    if not state.manager_url or not state.token:
        log.warning('token validation skipped: manager_url/token missing')
        return {'valid': False, 'reason': 'manager_auth_missing'}

    url = f"{state.manager_url.rstrip('/')}/auth/verify-token"
    body = json.dumps({
        'token': token,
        'server_id': (server_id or state.server_id),
        'recheck': bool(recheck_username),
        'username': (recheck_username or ''),
        'connection_id': (connection_id or ''),
    }).encode('utf-8')
    req = urllib.request.Request(url, data=body, method='POST')
    req.add_header('Content-Type', 'application/json')
    req.add_header('Authorization', f'Bearer {state.token}')

    def verify_request() -> dict[str, Any]:
        with urlopen(req, timeout=8) as resp:
            return json.loads(resp.read().decode('utf-8'))

    try:
        data = await asyncio.to_thread(verify_request)
        if not data.get('ok'):
            return {'valid': False, 'reason': data.get('reason', 'verify_failed')}
        if not data.get('valid'):
            return {
                'valid': False,
                'allowed': bool(data.get('allowed', False)),
                'reason': data.get('reason', 'auth_invalid'),
                'username': data.get('username', ''),
                'server_id': data.get('server_id', state.server_id),
                'token_type': data.get('token_type', 'client'),
            }
        trader_id = data.get('trader_id')
        try:
            created = datetime.fromisoformat(data.get('trader_since') or '')
        except (TypeError, ValueError):
            created = None
        return {
            'valid': True,
            'allowed': bool(data.get('allowed', True)),
            'trader_id': trader_id if type(trader_id) is int and trader_id > 0 else None,
            'trader_since': created if created and created.utcoffset() is not None else None,
            'username': data.get('username', ''),
            'server_id': data.get('server_id', state.server_id),
            'token_type': data.get('token_type', 'client'),
            'reason': data.get('reason', ''),
        }
    except urllib.error.HTTPError as exc:
        log.warning('token verify failed: HTTP %s', exc.code)
        return {'valid': False, 'reason': f'http_{exc.code}'}
    except Exception as exc:
        log.warning('token verify failed: %s', exc)
        return {'valid': False, 'reason': 'verify_failed'}


async def _replace_existing_node_connections(ws: WebSocket, username: str, server_id: str) -> None:
    targets = [
        existing
        for existing, meta in list(_connections.items())
        if existing is not ws and (meta.get('server_id') or '') == server_id
    ]
    if not targets:
        return
    notice = {
        'type': 'FORCE_DISCONNECT',
        'id': f"replace_{int(time.time() * 1000)}",
        'timestamp': int(time.time() * 1000),
        'payload': {
            'code': 'CONNECTION_REPLACED',
            'reason': 'new_client_connection',
            'message': 'Connection replaced by a newer client session',
        },
    }
    for existing in targets:
        previous = _connections.get(existing, {})
        previous['profit_session_replaced'] = True
    for existing in targets:
        await _send_json_locked(existing, notice)
        try:
            await existing.close(code=_FORCE_DISCONNECT_CODE, reason='new_client_connection')
        except Exception:
            pass
    log.warning('Replaced %s existing connection(s) on %s for %s', len(targets), server_id, username)


async def _revalidate_connection(ws: WebSocket) -> bool:
    meta = _connections.get(ws)
    if not meta:
        return False
    now = time.time()
    if now - float(meta.get('last_auth_check') or 0) < _AUTH_RECHECK_INTERVAL:
        return True
    meta['last_auth_check'] = now
    result = await _validate_client_token(
        str(meta.get('client_token') or ''),
        str(meta.get('server_id') or state.server_id),
        recheck_username=str(meta.get('username') or ''),
        connection_id=str(meta.get('connection_id') or ''),
    )
    reason = str(result.get('reason') or 'auth_invalid')
    if result.get('valid') and result.get('allowed', True):
        if result.get('trader_id') == meta.get('trader_id'):
            return True
        reason = 'trader_identity_changed'
    if reason in _TRANSIENT_AUTH_ERRORS or reason.startswith('http_5'):
        log.warning('Client token recheck deferred after transient error: %s', reason)
        return True
    meta['auth'] = False
    error_code = 'AUTH_EXPIRED' if reason == 'auth_expired' else 'AUTH_INVALID'
    await _send_error(ws, error_code, 'Client authentication is no longer valid')
    try:
        await ws.close(code=4004, reason=reason[:120])
    except Exception:
        pass
    log.warning('Client access revoked during WS session: %s', reason)
    return False


async def _auth_recheck_loop(ws: WebSocket) -> None:
    """Revalidate Client access without delaying application PING/PONG traffic."""
    try:
        while ws in _connections:
            await asyncio.sleep(_AUTH_RECHECK_INTERVAL)
            if ws not in _connections:
                return
            if not await _revalidate_connection(ws):
                return
    except asyncio.CancelledError:
        return


async def _send_error(ws: WebSocket, code: str, message: str, trace_id: str = ''):
    resp = {
        'type': 'ERROR',
        'id': '',
        'timestamp': int(time.time() * 1000),
        'payload': {'code': code, 'message': message, 'trace_id': trace_id},
    }
    try:
        await _send_json_locked(ws, resp)
    except Exception:
        pass


def _error_response(code: str, message: str, trace_id: str = '') -> dict[str, Any]:
    return {
        'type': 'ERROR',
        'id': '',
        'timestamp': int(time.time() * 1000),
        'payload': {'code': code, 'message': message, 'trace_id': trace_id},
    }


async def _route_message(
    msg_type: str,
    msg: dict[str, Any],
    session_id: str,
    trace_id: str = '',
    conn: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    from ..services.message_log import on_recv, on_send

    on_recv(session_id, msg_type, _redact_sensitive_payload(msg.get('payload')), trace_id=trace_id)
    handler = _MESSAGE_HANDLERS.get(msg_type)
    if handler is None:
        log.warning('Unknown message type: %s from %s', msg_type, session_id)
        err_resp = _error_response('UNKNOWN_TYPE', f'Unknown message type: {msg_type}', trace_id=trace_id)
        on_send(session_id, err_resp['type'], err_resp['payload'], False, trace_id=trace_id)
        return err_resp

    try:
        response = await handler(msg, session_id, trace_id, conn or {})
        if response is not None:
            on_send(
                session_id,
                response.get('type', 'UNKNOWN'),
                _redact_sensitive_payload(response.get('payload')),
                True,
                trace_id=trace_id,
            )
        return response
    except Exception as exc:
        log.error('Handler error for %s: %s', msg_type, exc, exc_info=True)
        err_resp = _error_response('INTERNAL_ERROR', '交易服务处理失败，请稍后重试', trace_id=trace_id)
        on_send(session_id, 'ERROR', err_resp.get('payload'), False, trace_id=trace_id)
        return err_resp


def _redact_sensitive_payload(payload: Any) -> Any:
    if not isinstance(payload, dict):
        return payload
    redacted = dict(payload)
    for key in (
        'password',
        'account_password',
        'token',
        'secret',
        'otp',
        'challenge_token',
    ):
        if key in redacted:
            redacted[key] = '***'
    return redacted


async def _handle_economic_query(msg: dict[str, Any], sid: str, trace_id: str = '', conn: dict[str, Any] | None = None) -> dict[str, Any]:
    from ..services.economic_data import get_all_indicators, get_indicator

    payload = msg.get('payload', {})
    indicator = payload.get('indicator')
    log.info('[%s] ECONOMIC_DATA_QUERY: indicator=%s', sid, indicator or '(all)')
    data = get_indicator(indicator) if indicator else get_all_indicators()
    return {
        'type': 'ECONOMIC_DATA_RESPONSE',
        'id': msg.get('id', ''),
        'timestamp': int(time.time() * 1000),
        'payload': {'data': data or {}, 'status': 'ok', 'trace_id': trace_id},
    }


async def _handle_status_query(msg: dict[str, Any], sid: str, trace_id: str = '', conn: dict[str, Any] | None = None) -> dict[str, Any]:
    from ..services.config_sync import get_client_trading_status

    return {
        'type': 'STATUS_RESPONSE',
        'id': msg.get('id', ''),
        'timestamp': int(time.time() * 1000),
        'payload': {
            'status': 'ok',
            'broker_detail': get_client_trading_status(),
            'trace_id': trace_id,
        },
    }


async def _handle_summary_report(msg: dict[str, Any], sid: str, trace_id: str = '', conn: dict[str, Any] | None = None) -> dict[str, Any]:
    from ..services.economic_data import generate_summary_report

    report = generate_summary_report()
    return {
        'type': 'SUMMARY_REPORT',
        'id': msg.get('id', ''),
        'timestamp': int(time.time() * 1000),
        'payload': {'report': report, 'status': 'ok', 'trace_id': trace_id},
    }


async def _handle_order_submit(msg: dict[str, Any], sid: str, trace_id: str = '', conn: dict[str, Any] | None = None) -> dict[str, Any]:
    from ..services.trading_svc import place_order

    payload = msg.get('payload', {})
    result = await place_order(
        params=payload,
        session_id=sid,
        trader_id=(conn or {}).get('trader_id'),
        username=(conn or {}).get('username', ''),
        server_id=(conn or {}).get('server_id', state.server_id),
        trace_id=trace_id,
    )
    return {
        'type': 'ORDER_RESPONSE',
        'id': msg.get('id', ''),
        'timestamp': int(time.time() * 1000),
        'payload': result,
    }


async def _handle_order_cancel(msg: dict[str, Any], sid: str, trace_id: str = '', conn: dict[str, Any] | None = None) -> dict[str, Any]:
    from ..services.trading_svc import cancel_order

    payload = msg.get('payload', {})
    result = await cancel_order(
        order_id=payload.get('order_id', ''),
        session_id=sid,
        username=(conn or {}).get('username', ''),
        server_id=(conn or {}).get('server_id', state.server_id),
        trace_id=trace_id,
    )
    return {
        'type': 'ORDER_CANCEL_RESPONSE',
        'id': msg.get('id', ''),
        'timestamp': int(time.time() * 1000),
        'payload': result,
    }


async def _handle_position_query(msg: dict[str, Any], sid: str, trace_id: str = '', conn: dict[str, Any] | None = None) -> dict[str, Any]:
    from ..services.trading_svc import get_positions

    payload = msg.get('payload', {})
    filters = {'symbols': payload['symbols']} if payload.get('symbols') else None
    result = await get_positions(
        filters=filters,
        session_id=sid,
        username=(conn or {}).get('username', ''),
        server_id=(conn or {}).get('server_id', state.server_id),
        trace_id=trace_id,
    )
    return {
        'type': 'POSITION_RESPONSE',
        'id': msg.get('id', ''),
        'timestamp': int(time.time() * 1000),
        'payload': result,
    }


async def _handle_order_query(msg: dict[str, Any], sid: str, trace_id: str = '', conn: dict[str, Any] | None = None) -> dict[str, Any]:
    from ..services.trading_svc import get_orders

    payload = msg.get('payload', {})
    mode = (payload.get('mode') or 'live').lower()
    if mode not in ('live', 'all'):
        mode = 'live'
    result = await get_orders(
        mode=mode,
        session_id=sid,
        username=(conn or {}).get('username', ''),
        server_id=(conn or {}).get('server_id', state.server_id),
        trace_id=trace_id,
    )
    return {
        'type': 'ORDER_LIST_RESPONSE',
        'id': msg.get('id', ''),
        'timestamp': int(time.time() * 1000),
        'payload': result,
    }


async def _handle_daily_activity_query(
    msg: dict[str, Any],
    sid: str,
    trace_id: str = '',
    conn: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from ..services.trading_svc import get_account_activity

    payload = msg.get('payload', {})
    result = await get_account_activity(
        trade_date=str(payload.get('trade_date') or ''),
        session_id=sid,
        username=(conn or {}).get('username', ''),
        server_id=(conn or {}).get('server_id', state.server_id),
        trace_id=trace_id,
    )
    return {
        'type': 'DAILY_ACTIVITY_RESPONSE',
        'id': msg.get('id', ''),
        'timestamp': int(time.time() * 1000),
        'payload': result,
    }


async def _handle_realized_gross_query(msg: dict[str, Any], sid: str, trace_id: str = '', conn: dict[str, Any] | None = None) -> dict[str, Any]:
    from ..services.trading_svc import get_realized_gross

    username = (conn or {}).get('username')
    server_id = (conn or {}).get('server_id')
    trader_id = (conn or {}).get('trader_id')

    def session_is_current() -> bool:
        if not username or not server_id or not sid:
            return False
        # A replacement session is registered before the old socket finishes closing.
        for current in reversed(_connections.values()):
            if current.get('server_id') == server_id:
                return (current.get('auth') is True and not current.get('profit_session_replaced')
                        and current.get('session_id') == sid
                        and current.get('username') == username
                        and current.get('trader_id') == trader_id)
        return False

    return {
        'type': 'REALIZED_GROSS_RESPONSE',
        'id': msg.get('id', ''),
        'timestamp': int(time.time() * 1000),
        'payload': await get_realized_gross(trace_id=trace_id, trader_id=trader_id,
                                            trader_since=(conn or {}).get('trader_since'),
                                            session_is_current=session_is_current),
    }


async def _handle_quote_subscribe(msg: dict[str, Any], sid: str, trace_id: str = '', conn: dict[str, Any] | None = None) -> dict[str, Any]:
    from ..services.quote_provider import handle_subscribe, handle_unsubscribe

    payload = msg.get('payload', {})
    action = payload.get('action', 'subscribe')
    symbols = payload.get('symbols', [])
    result = await handle_unsubscribe(symbols=symbols, session_id=sid) if action == 'unsubscribe' else await handle_subscribe(
        symbols=symbols,
        session_id=sid,
        force_refresh=bool(payload.get('force_refresh', False)),
        price_source=str(payload.get('price_source') or ''),
        timeout_ms=int(payload.get('timeout_ms') or 5000),
        deadline_ms=int(payload.get('deadline_ms') or 0),
    )
    if isinstance(result, dict) and 'trace_id' not in result:
        result['trace_id'] = trace_id
    return {
        'type': 'QUOTE_ACK',
        'id': msg.get('id', ''),
        'timestamp': int(time.time() * 1000),
        'payload': result,
    }


async def _handle_broker_status_query(msg: dict[str, Any], sid: str, trace_id: str = '', conn: dict[str, Any] | None = None) -> dict[str, Any]:
    from ..services.config_sync import get_client_trading_status
    broker_detail = get_client_trading_status()
    return {
        'type': 'BROKER_STATUS_RESPONSE',
        'id': msg.get('id', ''),
        'timestamp': int(time.time() * 1000),
        'payload': {
            'success': True,
            'code': 'BROKER_STATUS_OK',
            'message': 'ok',
            'broker_detail': broker_detail,
            'trace_id': trace_id,
        },
    }


_MESSAGE_HANDLERS: dict[str, Callable[..., Any]] = {
    'ECONOMIC_DATA_QUERY': _handle_economic_query,
    'STATUS_QUERY': _handle_status_query,
    'SUMMARY_REPORT': _handle_summary_report,
    'ORDER_SUBMIT': _handle_order_submit,
    'ORDER_CANCEL': _handle_order_cancel,
    'POSITION_QUERY': _handle_position_query,
    'ORDER_QUERY': _handle_order_query,
    'DAILY_ACTIVITY_QUERY': _handle_daily_activity_query,
    'REALIZED_GROSS_QUERY': _handle_realized_gross_query,
    'QUOTE_SUBSCRIBE': _handle_quote_subscribe,
    'BROKER_STATUS_QUERY': _handle_broker_status_query,
}


async def broadcast_message(message: dict[str, Any] | str, *, profit_owner: int | None = None):
    text = json.dumps(message, ensure_ascii=False) if isinstance(message, dict) else message
    account_refresh = None
    if profit_owner is not None and isinstance(message, dict):
        account_refresh = json.dumps({
            "type": "POSITION_INVALIDATED", "id": message["id"], "timestamp": message["timestamp"],
            "payload": {"event_id": message["id"], "reason": "account_update"},
        })
    disconnected: list[WebSocket] = []
    for ws, meta in list(_connections.items()):
        outgoing = account_refresh if account_refresh and meta.get("trader_id") != profit_owner else text
        if not await _send_text_locked(ws, outgoing):
            disconnected.append(ws)

    for ws in disconnected:
        conn = _pop_connection(ws)
        _cleanup_connection_artifacts(conn)


async def broadcast_quote_message(message: dict[str, Any]):
    from ..services.quote_provider import session_has_subscription

    payload = message.get('payload', {}) if isinstance(message.get('payload', {}), dict) else {}
    symbol = str(payload.get('symbol') or '').strip().upper()
    if not symbol:
        return

    text = json.dumps(message, ensure_ascii=False)
    disconnected: list[WebSocket] = []
    for ws, meta in list(_connections.items()):
        sid = meta.get('session_id', '')
        if not session_has_subscription(sid, symbol):
            continue
        if not await _send_text_locked(ws, text):
            disconnected.append(ws)

    for ws in disconnected:
        conn = _pop_connection(ws)
        _cleanup_connection_artifacts(conn)



async def force_disconnect_all_clients(reason: str = 'admin_force_release') -> dict[str, Any]:
    targets = list(_connections.keys())
    total = len(targets)
    if total == 0:
        return {'ok': True, 'kicked': 0, 'message': 'no_active_clients'}

    notice = {
        'type': 'FORCE_DISCONNECT',
        'id': f"fd_{int(time.time() * 1000)}",
        'timestamp': int(time.time() * 1000),
        'payload': {
            'code': 'ADMIN_FORCE_RELEASE',
            'reason': reason,
            'message': 'Connection released by Server Manager',
        },
    }

    kicked = 0
    for ws in targets:
        try:
            await _send_json_locked(ws, notice)
        except Exception:
            pass
        try:
            await ws.close(code=_FORCE_DISCONNECT_CODE, reason=reason[:120])
        except Exception:
            pass
        kicked += 1

    log.warning('[WS] Force disconnected %s/%s client(s), reason=%s', kicked, total, reason)
    return {'ok': True, 'kicked': kicked, 'message': 'force_disconnected'}


def get_connection_count() -> int:
    return len(_connections)
