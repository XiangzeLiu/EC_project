import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Server_manager"))
sys.path.insert(0, str(ROOT))

os.environ.setdefault("SM_DNSPOD_MODE", "mock")
os.environ.setdefault("SM_DOMAIN_POOL_REQUIRED", "1")
os.environ.setdefault("SM_ALLOWED_HOSTS", "testserver,localhost,127.0.0.1")
os.environ.setdefault("SM_LOG_LEVEL", "CRITICAL")
os.environ.setdefault("SM_CADDY_AUTO_MANAGE", "0")

import auth
import config as sm_config
import database
import main as sm_main
import node_state
from fastapi.testclient import TestClient

from Client.network.ts_websocket import TSAuthenticationError, TSWebSocketClient
from Client.ui_qt.ts_connection_coordinator import TSConnectionCoordinator
from Client import constants as client_constants
from Client.services.trading_session import TradingSession
from Client.ui_qt import main_window as client_main_window
from Trader_Server import config as ts_config
from Trader_Server.services import registration
from Trader_Server.services.trading_svc import _validate_order_params
from Trader_Server.network import ws_server as ts_ws_server
from Trader_Server.services import quote_provider as ts_quote_provider
from Trader_Server.services import trading_svc as ts_trading_svc


class AccessChainTests(unittest.TestCase):
    def test_client_config_scope_is_stable_and_isolates_account_and_broker(self):
        from Server_manager.routers.auth_router import _client_config_scope

        reference = _client_config_scope("TraderA", "interactive_brokers")
        self.assertRegex(reference, r"^[a-f0-9]{64}$")
        self.assertEqual(reference, _client_config_scope("TraderA", "INTERACTIVE_BROKERS"))
        self.assertNotEqual(reference, _client_config_scope("tradera", "interactive_brokers"))
        self.assertNotEqual(reference, _client_config_scope("TraderA", "tastytrade"))

    def test_login_returns_opaque_scope_for_its_account_and_broker(self):
        from Server_manager.routers.auth_router import _client_config_scope

        database.create_account(
            "scope-trader",
            "pw",
            "wss://ts-01.example.com/ws",
            "Interactive_Brokers",
            role="trader",
        )

        response = self.client.post("/auth/login", json={
            "username": "scope-trader",
            "password": "pw",
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["config_scope"],
            _client_config_scope("scope-trader", "Interactive_Brokers"),
        )

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        database._DB_PATH = str(Path(self.temp_dir.name) / "sm.db")
        database.init_db()
        node_state.manager._states.clear()
        sm_config.active_client_tokens.clear()
        sm_main._admin_sessions.clear()
        sm_main._ib_validation_jobs.clear()
        sm_main._ib_validation_job_events.clear()
        sm_main._ib_validation_cache.clear()
        self.original_admin_check = sm_main._is_admin_logged_in
        self.original_probe = sm_main._probe_ts_request_alive
        sm_main._is_admin_logged_in = lambda request: True
        sm_main._probe_ts_request_alive = lambda req, request_id, timeout_s=10: ("ok", "")
        self.client = TestClient(sm_main.app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        sm_main._is_admin_logged_in = self.original_admin_check
        sm_main._probe_ts_request_alive = self.original_probe
        node_state.manager._states.clear()
        sm_config.active_client_tokens.clear()
        sm_main._ib_validation_jobs.clear()
        sm_main._ib_validation_job_events.clear()
        sm_main._ib_validation_cache.clear()
        self.temp_dir.cleanup()

    def test_client_login_rejects_removed_json_and_default_credentials(self):
        for username, password in (
            ("test_servermanager", "pass_servermanager"),
            ("admin", "changeme123"),
        ):
            response = self.client.post(
                "/auth/login",
                json={"username": username, "password": password},
            )
            self.assertEqual(response.status_code, 401)

    def test_ib_approval_requires_recent_validated_account_and_locks_broker(self):
        imported = self.client.post(
            "/api/domain-pool/import",
            json={"domains": ["ib-approval.ts.scjrdomain.com"]},
        ).json()
        self.assertTrue(imported["ok"])
        secret = "v" * 40
        registered = self.client.post(
            "/nodes/register-request",
            json={
                "node_name": "ib-approval",
                "region": "IB",
                "host": "8.8.8.8",
                "public_ip": "8.8.8.8",
                "validation_secret": secret,
            },
        ).json()
        self.assertTrue(registered["ok"], registered)
        stored_hash = database.get_node_request_validation_token_hash(registered["request_id"])
        self.assertTrue(stored_hash)
        self.assertNotEqual(stored_hash, secret)

        missing_validation = self.client.post(
            f"/api/nodes/{registered['request_id']}/approve",
            json={"broker_type": "IB", "credentials": {"account_id": "U1"}},
        ).json()
        self.assertFalse(missing_validation["ok"])
        self.assertEqual(missing_validation["code"], "IB_VALIDATION_REQUIRED")

        sm_main._ib_validation_cache[registered["request_id"]] = {
            "accounts": [{"account_id": "U1"}],
            "expires_at": time.time() + 300,
        }
        switched = self.client.post(
            f"/api/nodes/{registered['request_id']}/approve",
            json={"broker_type": "TT", "credentials": {}},
        ).json()
        self.assertFalse(switched["ok"])

        approved = self.client.post(
            f"/api/nodes/{registered['request_id']}/approve",
            json={"broker_type": "IB", "credentials": {"account_id": "U1"}},
        ).json()
        self.assertTrue(approved["ok"], approved)
        config = database.get_node_broker_config(approved["server_id"])
        self.assertEqual(config["broker_type"], "interactive_brokers")
        self.assertEqual(
            config["credentials"],
            {"host": "127.0.0.1", "port": 4001, "client_id": 1, "account_id": "U1"},
        )

    def test_ib_registration_and_legacy_validation_require_registration_identity(self):
        rejected = self.client.post(
            "/nodes/register-request",
            json={
                "node_name": "ib-no-secret",
                "region": "IB",
                "host": "8.8.8.8",
                "public_ip": "8.8.8.8",
            },
        ).json()
        self.assertFalse(rejected["ok"])
        self.assertIn("validation identity", rejected["error"])

        request_id = "req_legacy_ib_without_validation_identity"
        created = database.create_node_request(
            request_id=request_id,
            node_name="legacy-ib",
            region="IB",
            host="8.8.4.4",
            public_ip="8.8.4.4",
            validation_token_hash="",
        )
        self.assertIsNotNone(created)
        validation = self.client.post(
            f"/api/nodes/requests/{request_id}/interactive-brokers/validate",
            json={},
        ).json()
        self.assertFalse(validation["ok"])
        self.assertEqual(validation["code"], "IB_REGISTRATION_IDENTITY_MISSING")

    def test_ib_approval_rejects_expired_cache_missing_account_and_unvalidated_account(self):
        secret = "e" * 40
        registered = self.client.post(
            "/nodes/register-request",
            json={
                "node_name": "ib-cache-guard",
                "region": "IB",
                "host": "1.0.0.1",
                "public_ip": "1.0.0.1",
                "validation_secret": secret,
            },
        ).json()
        request_id = registered["request_id"]
        sm_main._ib_validation_cache[request_id] = {
            "accounts": [{"account_id": "U1"}],
            "expires_at": time.time() - 1,
        }
        expired = self.client.post(
            f"/api/nodes/{request_id}/approve",
            json={"broker_type": "IB", "credentials": {"account_id": "U1"}},
        ).json()
        self.assertFalse(expired["ok"])
        self.assertEqual(expired["code"], "IB_VALIDATION_REQUIRED")

        sm_main._ib_validation_cache[request_id] = {
            "accounts": [{"account_id": "U1"}],
            "expires_at": time.time() + 300,
        }
        missing = self.client.post(
            f"/api/nodes/{request_id}/approve",
            json={"broker_type": "IB", "credentials": {}},
        ).json()
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["code"], "IB_ACCOUNT_REQUIRED")

        unvalidated = self.client.post(
            f"/api/nodes/{request_id}/approve",
            json={"broker_type": "IB", "credentials": {"account_id": "U2"}},
        ).json()
        self.assertFalse(unvalidated["ok"])
        self.assertEqual(unvalidated["code"], "IB_ACCOUNT_NOT_VALIDATED")
        self.assertEqual(database.get_node_request_by_id(request_id)["status"], "pending")

    def test_pending_ib_validation_poll_requires_registration_secret(self):
        secret = "s" * 40
        registered = self.client.post(
            "/nodes/register-request",
            json={
                "node_name": "ib-poll",
                "region": "IB",
                "host": "1.1.1.1",
                "public_ip": "1.1.1.1",
                "validation_secret": secret,
            },
        ).json()
        request_id = registered["request_id"]
        sm_main._ib_validation_jobs[request_id] = {
            "job_id": "job-1",
            "claimed": False,
            "expires_at": time.time() + 30,
        }
        denied = self.client.post(
            "/nodes/registration-validation/poll",
            headers={"Authorization": "Bearer wrong"},
            json={"request_id": request_id},
        )
        self.assertEqual(denied.status_code, 401)
        allowed = self.client.post(
            "/nodes/registration-validation/poll",
            headers={"Authorization": f"Bearer {secret}"},
            json={"request_id": request_id},
        ).json()
        self.assertTrue(allowed["ok"])
        self.assertEqual(allowed["job"]["job_id"], "job-1")
        self.assertEqual(allowed["job"]["credentials"]["port"], 4001)

    def test_pending_ib_validation_job_round_trip_caches_accounts(self):
        secret = "r" * 40
        registered = self.client.post(
            "/nodes/register-request",
            json={
                "node_name": "ib-round-trip",
                "region": "IB",
                "host": "9.9.9.9",
                "public_ip": "9.9.9.9",
                "validation_secret": secret,
            },
        ).json()
        request_id = registered["request_id"]
        holder = {}

        def run_admin_validation():
            holder["response"] = self.client.post(
                f"/api/nodes/requests/{request_id}/interactive-brokers/validate",
                json={},
            ).json()

        thread = threading.Thread(target=run_admin_validation)
        thread.start()
        deadline = time.time() + 3
        while request_id not in sm_main._ib_validation_jobs and time.time() < deadline:
            time.sleep(0.01)
        self.assertIn(request_id, sm_main._ib_validation_jobs)

        polled = self.client.post(
            "/nodes/registration-validation/poll",
            headers={"Authorization": f"Bearer {secret}"},
            json={"request_id": request_id},
        ).json()
        job_id = polled["job"]["job_id"]
        submitted = self.client.post(
            "/nodes/registration-validation/result",
            headers={"Authorization": f"Bearer {secret}"},
            json={
                "request_id": request_id,
                "job_id": job_id,
                "result": {"ok": True, "accounts": [{"account_id": "U100"}, {"account_id": "U200"}]},
            },
        ).json()
        self.assertTrue(submitted["ok"])
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertTrue(holder["response"]["ok"])
        self.assertEqual(len(holder["response"]["accounts"]), 2)
        cached = sm_main._get_fresh_ib_validation(request_id)
        self.assertEqual(cached["accounts"][0]["account_id"], "U100")

    def test_saved_ib_node_revalidates_account_without_broker_switch(self):
        self.client.post(
            "/api/domain-pool/import",
            json={"domains": ["ib-config.ts.scjrdomain.com"]},
        )
        secret = "c" * 40
        registered = self.client.post(
            "/nodes/register-request",
            json={
                "node_name": "ib-config",
                "region": "IB",
                "host": "4.4.4.4",
                "public_ip": "4.4.4.4",
                "validation_secret": secret,
            },
        ).json()
        request_id = registered["request_id"]
        sm_main._ib_validation_cache[request_id] = {
            "accounts": [{"account_id": "U1"}],
            "expires_at": time.time() + 300,
        }
        approved = self.client.post(
            f"/api/nodes/{request_id}/approve",
            json={"broker_type": "IB", "credentials": {"account_id": "U1"}},
        ).json()
        server_id = approved["server_id"]

        with patch.object(
            sm_main,
            "_validate_ib_accounts_on_ts",
            return_value=(True, {"ok": True, "accounts": [{"account_id": "U1"}, {"account_id": "U2"}]}),
        ):
            validated = self.client.post(
                f"/api/nodes/{server_id}/interactive-brokers/validate",
                json={},
            ).json()
        self.assertTrue(validated["ok"], validated)

        updated = self.client.put(
            f"/api/nodes/{server_id}/config",
            json={"broker_type": "IB", "credentials": {"account_id": "U2"}},
        ).json()
        self.assertTrue(updated["ok"], updated)
        config = database.get_node_broker_config(server_id)
        self.assertEqual(config["credentials"]["account_id"], "U2")

        switched = self.client.put(
            f"/api/nodes/{server_id}/config",
            json={"broker_type": "TT", "credentials": {}},
        ).json()
        self.assertFalse(switched["ok"])

    def _create_online_node(self, index: int, public_ip: str) -> tuple[dict, dict]:
        registered = self.client.post("/nodes/register-request", json={
            "node_name": f"ts-{index}",
            "region": "TT",
            "host": public_ip,
            "public_ip": public_ip,
        }).json()
        self.assertTrue(registered["ok"], registered)
        approved = self.client.post(
            f"/api/nodes/{registered['request_id']}/approve",
            json={"broker_type": "Test", "credentials": {}},
        ).json()
        self.assertTrue(approved["ok"], approved)
        request_row = database.get_node_request_by_id(registered["request_id"])
        heartbeat = self.client.post(
            "/nodes/heartbeat",
            headers={"Authorization": f"Bearer {request_row['token']}"},
            json={"ip": public_ip},
        ).json()
        self.assertEqual(heartbeat["status"], "ok")
        return approved, request_row

    def test_tastytrade_preview_validation_does_not_persist_credentials(self):
        registered = self.client.post("/nodes/register-request", json={
            "node_name": "tt-preview",
            "region": "TT",
            "host": "8.8.8.8",
            "public_ip": "8.8.8.8",
        }).json()
        validation_result = {
            "accounts": [{"account_number": "ACC-1", "is_closed": False, "can_trade": True}],
            "selected_account": {"account_number": "ACC-1", "is_closed": False, "can_trade": True},
            "warnings": [],
        }
        with patch.object(
            sm_main.tastytrade_validation,
            "validate_tastytrade_credentials",
            AsyncMock(return_value=validation_result),
        ):
            response = self.client.post(
                f"/api/nodes/requests/{registered['request_id']}/tastytrade/validate",
                json={"credentials": {"secret": "secret", "token": "token"}},
            ).json()

        self.assertTrue(response["ok"])
        self.assertEqual(response["selected_account"]["account_number"], "ACC-1")
        self.assertIsNone(database.get_node_broker_config("tt-preview"))

    def test_tastytrade_approval_revalidates_and_atomically_saves_selected_account(self):
        imported = self.client.post(
            "/api/domain-pool/import",
            json={"domains": ["tt-approval.ts.scjrdomain.com"]},
        ).json()
        self.assertTrue(imported["ok"])
        registered = self.client.post("/nodes/register-request", json={
            "node_name": "tt-approval",
            "region": "TT",
            "host": "8.8.8.8",
            "public_ip": "8.8.8.8",
        }).json()
        validation_result = {
            "accounts": [{"account_number": "ACC-1", "is_closed": False, "can_trade": True}],
            "selected_account": {"account_number": "ACC-1", "is_closed": False, "can_trade": True},
            "warnings": [],
        }
        validator = AsyncMock(return_value=validation_result)
        with patch.object(
            sm_main.tastytrade_validation,
            "validate_tastytrade_credentials",
            validator,
        ):
            approved = self.client.post(
                f"/api/nodes/{registered['request_id']}/approve",
                json={
                    "broker_type": "TT",
                    "credentials": {"secret": "secret", "token": "token", "account_number": ""},
                },
            ).json()

        self.assertTrue(approved["ok"], approved)
        self.assertEqual(validator.await_count, 1)
        config = database.get_node_broker_config(approved["server_id"])
        self.assertEqual(config["config_version"], 1)
        self.assertEqual(config["credentials"]["account_number"], "ACC-1")
        self.assertEqual(config["credentials"]["secret"], "secret")
        display = sm_main._get_realtime_nodes_for_display()
        node = next(row for row in display if row["server_id"] == approved["server_id"])
        public_credentials = node["broker_config"]["credentials"]
        self.assertNotIn("secret", public_credentials)
        self.assertNotIn("token", public_credentials)
        self.assertTrue(public_credentials["secret_configured"])

    def test_tastytrade_approval_cannot_bypass_failed_validation(self):
        registered = self.client.post("/nodes/register-request", json={
            "node_name": "tt-invalid",
            "region": "TT",
            "host": "8.8.4.4",
            "public_ip": "8.8.4.4",
        }).json()
        error = sm_main.tastytrade_validation.TastytradeValidationError(
            "TT_AUTH_INVALID",
            "Client Secret 或 Refresh Token 无效或不匹配",
        )
        with patch.object(
            sm_main.tastytrade_validation,
            "validate_tastytrade_credentials",
            AsyncMock(side_effect=error),
        ):
            response = self.client.post(
                f"/api/nodes/{registered['request_id']}/approve",
                json={"broker_type": "TT", "credentials": {"secret": "bad", "token": "bad"}},
            ).json()

        self.assertFalse(response["ok"])
        self.assertEqual(response["code"], "TT_AUTH_INVALID")
        self.assertEqual(database.get_node_request_by_id(registered["request_id"])["status"], "pending")

    def test_account_cannot_cross_query_occupy_or_verify_another_node(self):
        imported = self.client.post(
            "/api/domain-pool/import",
            json={"domains": [
                "ts-01.ts.scjrdomain.com",
                "ts-02.ts.scjrdomain.com",
            ]},
        ).json()
        self.assertTrue(imported["ok"])
        first, first_row = self._create_online_node(1, "8.8.8.8")
        second, second_row = self._create_online_node(2, "1.1.1.1")

        database.create_account(
            "trader-a",
            "pw",
            "wss://ts-01.ts.scjrdomain.com/ws",
            "TT",
            role="trader",
        )
        login = self.client.post("/auth/login", json={
            "username": "trader-a",
            "password": "pw",
            "force": False,
        }).json()
        headers = {"Authorization": f"Bearer {login['token']}"}

        other_status = self.client.get(
            "/api/accounts/se-status?address=wss%3A%2F%2Fts-02.ts.scjrdomain.com%2Fws",
            headers=headers,
        ).json()
        self.assertFalse(other_status["ok"])
        self.assertEqual(other_status["error"], "account_binding_mismatch")
        self.assertNotIn("address", other_status)

        other_occupy = self.client.post(
            f"/api/nodes/{second['server_id']}/occupy",
            headers=headers,
            json={"username": "trader-a", "connection_id": "conn-other"},
        ).json()
        self.assertFalse(other_occupy["ok"])
        self.assertEqual(other_occupy["error"], "node_not_bound_to_account")

        other_verify = self.client.post(
            "/auth/verify-token",
            headers={"Authorization": f"Bearer {second_row['token']}"},
            json={
                "token": login["token"],
                "server_id": second["server_id"],
                "connection_id": "conn-other",
            },
        ).json()
        self.assertFalse(other_verify["valid"])
        self.assertEqual(other_verify["reason"], "node_not_bound_to_account")

        own_status = self.client.get(
            "/api/accounts/se-status?address=wss%3A%2F%2Fts-01.ts.scjrdomain.com%2Fws",
            headers=headers,
        ).json()
        self.assertTrue(own_status["online"])
        self.assertNotIn("address", own_status)
        self.assertNotIn("occupied_by", own_status)
        self.assertNotIn("node_name", own_status)
        self.assertTrue(own_status["available_to_current_client"])
        own_occupy = self.client.post(
            f"/api/nodes/{first['server_id']}/occupy",
            headers=headers,
            json={"username": "trader-a", "connection_id": "conn-own"},
        ).json()
        self.assertTrue(own_occupy["ok"])
        own_verify = self.client.post(
            "/auth/verify-token",
            headers={"Authorization": f"Bearer {first_row['token']}"},
            json={
                "token": login["token"],
                "server_id": first["server_id"],
                "connection_id": "conn-own",
            },
        ).json()
        self.assertTrue(own_verify["valid"])
        account = database.get_account_by_username("trader-a")
        self.assertEqual(own_verify["trader_id"], account["id"])
        self.assertEqual(own_verify["trader_since"], account["created_at"])
        self.assertIsNotNone(datetime.fromisoformat(own_verify["trader_since"]).utcoffset())

    def test_domain_delete_requires_bound_node_to_be_deleted_first(self):
        imported = self.client.post("/api/domain-pool/import", json={
            "domains": ["www.ts01.scjrdomain.com"],
        }).json()
        self.assertTrue(imported["ok"], imported)

        approved, _row = self._create_online_node(1, "8.8.8.8")
        entry = database.list_ts_domain_pool()["items"][0]
        self.assertEqual(entry["status"], "occupied")

        blocked = self.client.post(
            f"/api/domain-pool/{entry['id']}/delete"
        ).json()
        self.assertFalse(blocked["ok"])
        self.assertIn("delete the TS node first", blocked["error"])

        deleted_node = self.client.post(
            f"/api/nodes/{approved['server_id']}/delete"
        ).json()
        self.assertTrue(deleted_node["ok"], deleted_node)
        self.assertEqual(
            database.get_ts_domain_pool_entry(entry["id"])["status"],
            "available",
        )
        released_entry = database.get_ts_domain_pool_entry(entry["id"])
        self.assertEqual(released_entry["assigned_server_id"], "")
        self.assertEqual(released_entry["assigned_node_name"], "")
        self.assertEqual(released_entry["assigned_ip"], "")

        deleted_domain = self.client.post(
            f"/api/domain-pool/{entry['id']}/delete"
        ).json()
        self.assertTrue(deleted_domain["ok"], deleted_domain)
        self.assertIsNone(database.get_ts_domain_pool_entry(entry["id"]))

    def test_expired_client_token_is_pruned(self):
        token = auth.generate_client_token("expired-user")
        sm_config.active_client_tokens[token]["created_at"] = (
            time.time() - sm_config.CLIENT_TOKEN_TTL_SECONDS - 1
        )
        self.assertEqual(auth.get_client_username(token), "")
        self.assertNotIn(token, sm_config.active_client_tokens)

    def test_expired_client_token_has_stable_reason(self):
        token = auth.generate_client_token("expired-reason-user")
        sm_config.active_client_tokens[token]["created_at"] = (
            time.time() - sm_config.CLIENT_TOKEN_TTL_SECONDS - 1
        )

        info, reason = auth.inspect_client_token(token)

        self.assertEqual(reason, "auth_expired")
        self.assertEqual(info["username"], "expired-reason-user")
        self.assertNotIn(token, sm_config.active_client_tokens)

    def test_se_status_returns_structured_auth_expiry(self):
        token = auth.generate_client_token("expired-status-user")
        sm_config.active_client_tokens[token]["created_at"] = (
            time.time() - sm_config.CLIENT_TOKEN_TTL_SECONDS - 1
        )

        response = self.client.get(
            "/api/accounts/se-status",
            headers={"Authorization": f"Bearer {token}"},
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "AUTH_EXPIRED")
        self.assertFalse(response.json()["online"])

    def test_client_login_uses_server_expiry_countdown(self):
        class LoginHttp:
            token = ""

            @staticmethod
            def post(path, payload):
                self.assertEqual(path, "/auth/login")
                self.assertFalse(payload["force"])
                return 200, {
                    "token": "client-token",
                    "se_address": "wss://ts.example.com/ws",
                    "expires_in": 300,
                    "config_scope": "b" * 64,
                }

        started = time.monotonic()
        session = TradingSession(LoginHttp())

        ok, _message = session.login("trader", "password")

        self.assertTrue(ok)
        self.assertEqual(session.auth_expires_in, 300)
        self.assertEqual(session.config_scope, "b" * 64)
        self.assertGreaterEqual(session.auth_deadline_monotonic, started + 299)
        self.assertLessEqual(session.auth_seconds_remaining(), 300)

    def test_expired_connection_recheck_releases_stale_occupation(self):
        self.client.post("/api/domain-pool/import", json={
            "domains": ["ts-01.ts.scjrdomain.com"],
        })
        approved, node_row = self._create_online_node(1, "8.8.8.8")
        database.create_account(
            "expiring-user",
            "pw",
            "wss://ts-01.ts.scjrdomain.com/ws",
            "TT",
            role="trader",
        )
        login = self.client.post("/auth/login", json={
            "username": "expiring-user",
            "password": "pw",
            "force": False,
        }).json()
        headers = {"Authorization": f"Bearer {login['token']}"}
        occupied = self.client.post(
            f"/api/nodes/{approved['server_id']}/occupy",
            headers=headers,
            json={"username": "expiring-user", "connection_id": "conn-expiring"},
        ).json()
        self.assertTrue(occupied["ok"])

        sm_config.active_client_tokens[login["token"]]["created_at"] = (
            time.time() - sm_config.CLIENT_TOKEN_TTL_SECONDS - 1
        )
        rechecked = self.client.post(
            "/auth/verify-token",
            headers={"Authorization": f"Bearer {node_row['token']}"},
            json={
                "token": login["token"],
                "server_id": approved["server_id"],
                "recheck": True,
                "username": "expiring-user",
                "connection_id": "conn-expiring",
            },
        ).json()
        self.assertFalse(rechecked["valid"])
        self.assertEqual(rechecked["reason"], "auth_expired")
        self.assertTrue(rechecked["occupation_released"])
        self.assertIsNone(
            node_state.manager.get_occupation_info(approved["server_id"])
        )

    def test_invalid_initial_token_cannot_release_occupation(self):
        self.client.post("/api/domain-pool/import", json={
            "domains": ["ts-01.ts.scjrdomain.com"],
        })
        approved, node_row = self._create_online_node(1, "8.8.8.8")
        state = node_state.manager.get(approved["server_id"])
        state.occupied_by = "current-user"
        state._connection_id = "conn-invalid"
        response = self.client.post(
            "/auth/verify-token",
            headers={"Authorization": f"Bearer {node_row['token']}"},
            json={
                "token": "invalid-token",
                "server_id": approved["server_id"],
                "username": "current-user",
                "connection_id": "conn-invalid",
            },
        ).json()
        self.assertFalse(response["valid"])
        self.assertFalse(response["occupation_released"])
        self.assertEqual(
            node_state.manager.get_occupation_info(approved["server_id"])["occupied_by"],
            "current-user",
        )

    def test_suspended_node_revokes_existing_client_connection(self):
        self.client.post("/api/domain-pool/import", json={
            "domains": ["ts-01.ts.scjrdomain.com"],
        })
        approved, node_row = self._create_online_node(1, "8.8.8.8")
        database.create_account(
            "suspended-node-user",
            "pw",
            "wss://ts-01.ts.scjrdomain.com/ws",
            "TT",
            role="trader",
        )
        login = self.client.post("/auth/login", json={
            "username": "suspended-node-user",
            "password": "pw",
            "force": False,
        }).json()
        occupied = self.client.post(
            f"/api/nodes/{approved['server_id']}/occupy",
            headers={"Authorization": f"Bearer {login['token']}"},
            json={"username": "suspended-node-user", "connection_id": "conn-suspended"},
        ).json()
        self.assertTrue(occupied["ok"])
        suspended = self.client.post(
            f"/api/nodes/{approved['server_id']}/suspend"
        ).json()
        self.assertTrue(suspended["ok"])

        rechecked = self.client.post(
            "/auth/verify-token",
            headers={"Authorization": f"Bearer {node_row['token']}"},
            json={
                "token": login["token"],
                "server_id": approved["server_id"],
                "recheck": True,
                "username": "suspended-node-user",
                "connection_id": "conn-suspended",
            },
        ).json()
        self.assertFalse(rechecked["valid"])
        self.assertEqual(rechecked["reason"], "node_suspended")
        self.assertTrue(rechecked["occupation_released"])
        self.assertIsNone(
            node_state.manager.get_occupation_info(approved["server_id"])
        )

    def test_force_login_invalidates_previous_token(self):
        database.create_account(
            "single-login",
            "pw",
            "wss://ts-01.ts.scjrdomain.com/ws",
            "TT",
            role="trader",
        )
        first = self.client.post("/auth/login", json={
            "username": "single-login",
            "password": "pw",
            "force": False,
        })
        self.assertEqual(first.status_code, 200)
        first_token = first.json()["token"]
        duplicate = self.client.post("/auth/login", json={
            "username": "single-login",
            "password": "pw",
            "force": False,
        })
        self.assertEqual(duplicate.status_code, 409)
        takeover = self.client.post("/auth/login", json={
            "username": "single-login",
            "password": "pw",
            "force": True,
        })
        self.assertEqual(takeover.status_code, 200)
        self.assertEqual(auth.get_client_username(first_token), "")

    def test_stale_recheck_cannot_release_takeover_session(self):
        self.client.post("/api/domain-pool/import", json={
            "domains": ["ts-01.ts.scjrdomain.com"],
        })
        approved, node_row = self._create_online_node(1, "8.8.8.8")
        database.create_account(
            "takeover-user",
            "pw",
            "wss://ts-01.ts.scjrdomain.com/ws",
            "TT",
            role="trader",
        )
        first = self.client.post("/auth/login", json={
            "username": "takeover-user",
            "password": "pw",
            "force": False,
        }).json()
        self.assertTrue(self.client.post(
            f"/api/nodes/{approved['server_id']}/occupy",
            headers={"Authorization": f"Bearer {first['token']}"},
            json={"username": "takeover-user", "connection_id": "conn-takeover-old"},
        ).json()["ok"])

        second = self.client.post("/auth/login", json={
            "username": "takeover-user",
            "password": "pw",
            "force": True,
        }).json()
        self.assertTrue(self.client.post(
            f"/api/nodes/{approved['server_id']}/occupy",
            headers={"Authorization": f"Bearer {second['token']}"},
            json={"username": "takeover-user", "connection_id": "conn-takeover-new"},
        ).json()["ok"])

        stale = self.client.post(
            "/auth/verify-token",
            headers={"Authorization": f"Bearer {node_row['token']}"},
            json={
                "token": first["token"],
                "server_id": approved["server_id"],
                "recheck": True,
                "username": "takeover-user",
                "connection_id": "conn-takeover-old",
            },
        ).json()
        self.assertFalse(stale["valid"])
        self.assertFalse(stale["occupation_released"])

        current = self.client.post(
            "/auth/verify-token",
            headers={"Authorization": f"Bearer {node_row['token']}"},
            json={
                "token": second["token"],
                "server_id": approved["server_id"],
                "connection_id": "conn-takeover-new",
            },
        ).json()
        self.assertTrue(current["valid"])

    def test_ts_disconnect_releases_only_matching_session(self):
        self.client.post("/api/domain-pool/import", json={
            "domains": ["ts-01.ts.scjrdomain.com"],
        })
        approved, node_row = self._create_online_node(1, "8.8.8.8")
        database.create_account(
            "disconnect-user",
            "pw",
            "wss://ts-01.ts.scjrdomain.com/ws",
            "TT",
            role="trader",
        )
        first = self.client.post("/auth/login", json={
            "username": "disconnect-user",
            "password": "pw",
            "force": False,
        }).json()
        self.assertTrue(self.client.post(
            f"/api/nodes/{approved['server_id']}/occupy",
            headers={"Authorization": f"Bearer {first['token']}"},
            json={"username": "disconnect-user", "connection_id": "conn-disconnect"},
        ).json()["ok"])

        wrong = self.client.post(
            "/nodes/release-occupation",
            headers={"Authorization": f"Bearer {node_row['token']}"},
            json={
                "server_id": approved["server_id"],
                "username": "disconnect-user",
                "client_token": "another-session-token",
                "connection_id": "conn-disconnect",
            },
        ).json()
        self.assertTrue(wrong["ok"])
        self.assertFalse(wrong["released"])

        released = self.client.post(
            "/nodes/release-occupation",
            headers={"Authorization": f"Bearer {node_row['token']}"},
            json={
                "server_id": approved["server_id"],
                "username": "disconnect-user",
                "client_token": first["token"],
                "connection_id": "conn-disconnect",
            },
        ).json()
        self.assertTrue(released["ok"])
        self.assertTrue(released["released"])
        self.assertIsNone(
            node_state.manager.get_occupation_info(approved["server_id"])
        )

    def test_old_connection_cannot_release_new_reconnect(self):
        self.client.post("/api/domain-pool/import", json={
            "domains": ["ts-01.ts.scjrdomain.com"],
        })
        approved, node_row = self._create_online_node(1, "8.8.8.8")
        database.create_account(
            "reconnect-user",
            "pw",
            "wss://ts-01.ts.scjrdomain.com/ws",
            "TT",
            role="trader",
        )
        login = self.client.post("/auth/login", json={
            "username": "reconnect-user",
            "password": "pw",
            "force": False,
        }).json()
        client_headers = {"Authorization": f"Bearer {login['token']}"}
        node_headers = {"Authorization": f"Bearer {node_row['token']}"}

        first_connection = "conn-reconnect-old"
        second_connection = "conn-reconnect-new"
        self.assertTrue(self.client.post(
            f"/api/nodes/{approved['server_id']}/occupy",
            headers=client_headers,
            json={"username": "reconnect-user", "connection_id": first_connection},
        ).json()["ok"])
        self.assertTrue(self.client.post(
            "/auth/verify-token",
            headers=node_headers,
            json={
                "token": login["token"],
                "server_id": approved["server_id"],
                "connection_id": first_connection,
            },
        ).json()["valid"])

        self.assertTrue(self.client.post(
            f"/api/nodes/{approved['server_id']}/occupy",
            headers=client_headers,
            json={"username": "reconnect-user", "connection_id": second_connection},
        ).json()["ok"])
        self.assertTrue(self.client.post(
            "/auth/verify-token",
            headers=node_headers,
            json={
                "token": login["token"],
                "server_id": approved["server_id"],
                "connection_id": second_connection,
            },
        ).json()["valid"])

        stale_release = self.client.post(
            "/nodes/release-occupation",
            headers=node_headers,
            json={
                "server_id": approved["server_id"],
                "username": "reconnect-user",
                "client_token": login["token"],
                "connection_id": first_connection,
            },
        ).json()
        self.assertFalse(stale_release["released"])
        occupation = node_state.manager.get_occupation_info(approved["server_id"])
        self.assertEqual(occupation["occupied_by"], "reconnect-user")
        self.assertTrue(occupation["connection_confirmed"])

        current_release = self.client.post(
            "/nodes/release-occupation",
            headers=node_headers,
            json={
                "server_id": approved["server_id"],
                "username": "reconnect-user",
                "client_token": login["token"],
                "connection_id": second_connection,
            },
        ).json()
        self.assertTrue(current_release["released"])

    def test_unconfirmed_connection_reservation_expires_without_offlining_ts(self):
        self.client.post("/api/domain-pool/import", json={
            "domains": ["ts-01.ts.scjrdomain.com"],
        })
        approved, _node_row = self._create_online_node(1, "8.8.8.8")
        state = node_state.manager.get(approved["server_id"])
        ok, error = node_state.manager.occupy(
            approved["server_id"],
            "reserved-user",
            "reserved-token",
            "conn-never-arrived",
        )
        self.assertTrue(ok, error)
        state._reservation_deadline = time.time() - 1

        expired = node_state.manager.expire_unconfirmed_occupations()
        self.assertEqual(expired, [approved["server_id"]])
        self.assertEqual(state.status, "online")
        self.assertIsNone(node_state.manager.get_occupation_info(approved["server_id"]))

    def test_occupied_heartbeat_uses_transition_window_until_real_heartbeat(self):
        self.client.post("/api/domain-pool/import", json={
            "domains": ["ts-01.ts.scjrdomain.com"],
        })
        approved, _node_row = self._create_online_node(1, "8.8.8.8")
        state = node_state.manager.get(approved["server_id"])
        state.last_heartbeat = time.time() - 50
        ok, error = node_state.manager.occupy(
            approved["server_id"],
            "heartbeat-user",
            "heartbeat-token",
            "conn-heartbeat",
        )
        self.assertTrue(ok, error)
        self.assertGreater(state.heartbeat_timeout, 75)
        self.assertTrue(state.is_alive)

        node_state.manager.update_heartbeat(approved["server_id"], "8.8.8.8")
        self.assertEqual(state.heartbeat_timeout, node_state.OCCUPIED_HEARTBEAT_TIMEOUT)
        self.assertTrue(state._occupied_hb_confirmed)

    def test_db_load_never_restores_client_occupation(self):
        manager = node_state.NodeStateManager()
        manager.register({
            "server_id": "node-restarted",
            "node_name": "Restarted node",
            "req_status": "online",
            "last_heartbeat": datetime.now(timezone.utc).isoformat(),
            "occupied_by": "stale-client",
        })
        self.assertIsNone(manager.get_occupation_info("node-restarted"))
        snapshot = manager.prepare_db_sync_data()[0]
        self.assertEqual(snapshot["occupied_by"], "")
        self.assertEqual(snapshot["occupied_at"], "")

    def test_admin_force_release_prefers_public_wss_endpoint(self):
        self.client.post("/api/domain-pool/import", json={
            "domains": ["ts-01.ts.scjrdomain.com"],
        })
        approved, _row = self._create_online_node(1, "8.8.8.8")
        state = node_state.manager.get(approved["server_id"])
        state.occupied_by = "trader-a"
        captured = []
        original_force = sm_main._force_disconnect_ts_clients
        try:
            def fake_force(endpoint, token, reason, timeout_s=8):
                captured.append(endpoint)
                return True, {"ok": True, "kicked": 1}

            sm_main._force_disconnect_ts_clients = fake_force
            result = self.client.post(
                f"/api/nodes/{approved['server_id']}/force-release"
            ).json()
            self.assertTrue(result["ok"])
            self.assertEqual(captured, ["wss://ts-01.ts.scjrdomain.com/ws"])
        finally:
            sm_main._force_disconnect_ts_clients = original_force

    def test_endpoint_normalization_uses_wss_for_bare_domain(self):
        self.assertEqual(
            TSWebSocketClient.normalize_endpoint("ts-01.ts.scjrdomain.com"),
            "wss://ts-01.ts.scjrdomain.com/ws",
        )
        self.assertEqual(
            TSWebSocketClient.normalize_endpoint("8.8.8.8"),
            "ws://8.8.8.8:8900/ws",
        )
        self.assertEqual(
            TSWebSocketClient.normalize_endpoint("ts-01.ts.scjrdomain.com:443"),
            "wss://ts-01.ts.scjrdomain.com:443/ws",
        )

    def test_pending_registration_is_resumed_without_new_submission(self):
        original_file = ts_config.REGISTER_STATE_FILE
        original_state = {
            "server_id": ts_config.state.server_id,
            "token": ts_config.state.token,
            "status": ts_config.state.status,
            "manager_url": ts_config.state.manager_url,
            "node_name": ts_config.state.node_name,
        }
        try:
            ts_config.REGISTER_STATE_FILE = Path(self.temp_dir.name) / ".register_state.json"
            ts_config.state.server_id = ""
            ts_config.state.token = ""
            ts_config.state.status = "registering"
            ts_config.save_register_state(
                "req_resume",
                "https://scjrdomain.com",
                "resume-node",
                "2099-01-01T00:00:00+00:00",
            )
            resumed = registration.submit_registration()
            self.assertTrue(resumed["resumed"])
            self.assertEqual(resumed["request_id"], "req_resume")
        finally:
            ts_config.REGISTER_STATE_FILE = original_file
            for key, value in original_state.items():
                setattr(ts_config.state, key, value)

    def test_extended_tif_values_are_accepted(self):
        base = {
            "symbol": "AAPL",
            "action": "Buy to Open",
            "qty": 1,
            "price": 100,
            "order_type": "limit",
        }
        for tif in ("EXT", "GTC_EXT"):
            normalized, error = _validate_order_params({**base, "tif": tif})
            self.assertIsNone(error)
            self.assertEqual(normalized["tif"], tif)

    def test_broker_health_is_independent_from_ts_status_and_occupation(self):
        manager = node_state.NodeStateManager()
        manager.register({
            "server_id": "health-node",
            "node_name": "Health node",
            "req_status": "online",
            "last_heartbeat": datetime.now(timezone.utc).isoformat(),
        })
        state = manager.get("health-node")
        self.assertEqual(manager.compute_display_status(state), "online")

        ok, error = manager.occupy("health-node", "trader-a", "token-a", "conn-a")
        self.assertTrue(ok, error)
        self.assertEqual(manager.compute_display_status(state), "occupied")

        self.assertTrue(manager.update_broker_health("health-node", {
            "level": "degraded",
            "code": "IB_GATEWAY_UNAVAILABLE",
            "message": "券商连接异常",
            "checked_at": time.time(),
            "schema_version": 1,
        }))
        self.assertEqual(state.status, "online")
        self.assertEqual(manager.compute_display_status(state), "degraded")
        self.assertEqual(manager.get_occupation_info("health-node")["occupied_by"], "trader-a")

        self.assertTrue(manager.update_broker_health("health-node", {
            "level": "healthy",
            "checked_at": time.time(),
            "schema_version": 1,
        }))
        self.assertEqual(manager.compute_display_status(state), "degraded")
        self.assertTrue(manager.update_broker_health("health-node", {
            "level": "healthy",
            "checked_at": time.time(),
            "schema_version": 1,
        }))
        self.assertEqual(manager.compute_display_status(state), "occupied")

    def test_suspended_and_offline_take_priority_over_broker_degraded(self):
        manager = node_state.NodeStateManager()
        manager.register({
            "server_id": "priority-node",
            "node_name": "Priority node",
            "req_status": "online",
            "last_heartbeat": datetime.now(timezone.utc).isoformat(),
        })
        state = manager.get("priority-node")
        manager.update_broker_health("priority-node", {
            "level": "degraded",
            "code": "BROKER_RUNTIME_UNAVAILABLE",
            "checked_at": time.time(),
        })
        self.assertEqual(manager.compute_display_status(state), "degraded")

        ok, error = manager.set_suspended("priority-node")
        self.assertTrue(ok, error)
        self.assertEqual(manager.compute_display_status(state), "suspended")

        state.status = "online"
        state.last_heartbeat = time.time() - node_state.HEARTBEAT_TIMEOUT - 1
        self.assertEqual(manager.compute_display_status(state), "offline")

    def test_missing_broker_health_becomes_degraded_only_after_stale_window(self):
        manager = node_state.NodeStateManager()
        manager.register({
            "server_id": "legacy-node",
            "node_name": "Legacy node",
            "req_status": "online",
            "last_heartbeat": datetime.now(timezone.utc).isoformat(),
        })
        state = manager.get("legacy-node")
        self.assertEqual(manager.compute_display_status(state), "online")
        state.last_heartbeat = time.time() - 41
        self.assertEqual(manager.compute_display_status(state), "degraded")

    def test_invalid_broker_health_does_not_change_ts_state(self):
        manager = node_state.NodeStateManager()
        manager.register({
            "server_id": "invalid-health-node",
            "node_name": "Invalid health node",
            "req_status": "online",
            "last_heartbeat": datetime.now(timezone.utc).isoformat(),
        })
        state = manager.get("invalid-health-node")
        self.assertFalse(manager.update_broker_health("invalid-health-node", {
            "level": "broken",
            "code": "SECRET_SHOULD_NOT_BE_USED",
        }))
        self.assertEqual(state.status, "online")
        self.assertEqual(state.broker_health_level, "unknown")


class ClientConnectionLifecycleTests(unittest.TestCase):
    def test_read_only_session_can_query_but_cannot_trade_or_cancel(self):
        sent = []

        class FakeSE:
            is_connected = True

            @staticmethod
            def request_sync(msg_type, payload, timeout=10.0):
                sent.append(msg_type)
                if msg_type == "POSITION_QUERY":
                    return {"payload": {"success": True, "positions": []}}
                if msg_type == "ORDER_QUERY":
                    return {"payload": {"success": True, "orders": []}}
                return {"payload": {"success": True}}

        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.bind_se_client(FakeSE())
        session.set_broker_detail({
            "broker_type": "tastytrade",
            "connected": True,
            "capabilities": {
                "quotes": True,
                "positions": True,
                "order_query": True,
                "orders": False,
                "cancel_order": False,
            },
            "account": {"account_number": "READ-1", "authority_level": "read-only"},
        })

        self.assertFalse(session.can_trade())
        self.assertTrue(session.has_broker_capability("positions"))
        self.assertTrue(session.has_broker_capability("order_query"))
        self.assertEqual(session.get_today_activity(), [])
        order_ok, order_message = session.place_order("AAPL", 1, 100, "Buy to Open")
        cancel_ok, cancel_message = session.cancel_order("order-1")
        self.assertFalse(order_ok)
        self.assertFalse(cancel_ok)
        self.assertIn("只读", order_message)
        self.assertIn("只读", cancel_message)
        self.assertEqual(sent, ["POSITION_QUERY", "ORDER_QUERY"])

    def test_client_session_has_no_runtime_broker_login_or_logout_api(self):
        self.assertFalse(hasattr(TradingSession, "broker_login"))
        self.assertFalse(hasattr(TradingSession, "broker_logout"))

    def test_select_uses_dark_qt_popup_view(self):
        class FakePopup:
            def __init__(self, parent):
                self.parent = parent
                self.object_name = ""
                self.uniform_items = False
                self.mouse_tracking = False
                self.style = ""

            def setObjectName(self, value):
                self.object_name = value

            def setUniformItemSizes(self, value):
                self.uniform_items = value

            def setMouseTracking(self, value):
                self.mouse_tracking = value

            def setStyleSheet(self, value):
                self.style = value

        class FakeCombo:
            def __init__(self):
                self.view = None

            def setView(self, value):
                self.view = value

            def addItems(self, values):
                self.values = values

            def setCurrentText(self, value):
                self.value = value

            def setMinimumHeight(self, value):
                self.minimum_height = value

            def setMaxVisibleItems(self, value):
                self.max_visible_items = value

        with patch.object(client_main_window, "QComboBox", FakeCombo), patch.object(client_main_window, "QListView", FakePopup):
            combo = client_main_window.make_select("Limit", ["Limit", "Market"])

        self.assertEqual(combo.view.object_name, "comboPopup")
        self.assertTrue(combo.view.uniform_items)
        self.assertTrue(combo.view.mouse_tracking)
        self.assertIn(f"background: {client_main_window.theme.INPUT_BG}", combo.view.style)
        self.assertIn(f"color: {client_main_window.theme.TEXT_PRIMARY}", combo.view.style)
        self.assertIn("color: #FFFFFF", combo.view.style)
        self.assertEqual(combo.max_visible_items, 8)

    def test_positions_refresh_interval_is_fifteen_seconds(self):
        self.assertEqual(client_constants.POSITIONS_INTERVAL, 15000)

    def test_client_retries_quotes_after_broker_reconnect(self):
        retried = []
        fake_window = SimpleNamespace(
            _sync_quote_subscriptions_async=lambda force_resubscribe=False: retried.append(force_resubscribe),
            _apply_broker_status_ui=lambda: None,
            _refresh_positions=lambda: None,
            _refresh_orders=lambda: None,
            session=None,
        )

        client_main_window.TradingTerminalQt._handle_se_message_ui(
            fake_window,
            {"type": "BROKER_STATUS_CHANGE", "payload": {"status": "reconnected"}},
        )

        self.assertEqual(retried, [True])

    def test_broker_capability_only_disables_order_submission_buttons(self):
        class FakeWidget:
            def __init__(self):
                self.enabled = True

            def setEnabled(self, enabled):
                self.enabled = enabled

        slot = client_main_window.TradingSlot(1)
        slot.symbol = FakeWidget()
        slot.order_type = FakeWidget()
        slot.tif = FakeWidget()
        slot.price = FakeWidget()
        slot.buy = FakeWidget()
        slot.sell = FakeWidget()

        slot.set_trade_enabled(False)
        self.assertFalse(slot.buy.enabled)
        self.assertFalse(slot.sell.enabled)
        for widget in (slot.symbol, slot.order_type, slot.tif, slot.price):
            self.assertTrue(widget.enabled)

        slot.set_trade_enabled(True)
        self.assertTrue(slot.buy.enabled)
        self.assertTrue(slot.sell.enabled)

    def test_main_connection_flow_creates_one_durable_websocket(self):
        instances = []
        occupied = []

        class FakeWebSocketClient:
            @staticmethod
            def normalize_endpoint(endpoint, default_port=8900):
                return f"wss://{endpoint}/ws"

            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.connection_id = "conn-single-durable"
                self.started = False
                instances.append(self)

            def start(self):
                self.started = True

            def stop(self, wait=True):
                self.started = False

        class FakeHttp:
            token = "client-token"

            @staticmethod
            def get(path):
                return 200, {
                    "ok": True,
                    "online": True,
                    "server_id": "node-1",
                    "occupied_by": "",
                }

            @staticmethod
            def post(path, payload):
                if path.endswith("/occupy"):
                    occupied.append(payload["connection_id"])
                return 200, {"ok": True}

        coordinator = TSConnectionCoordinator(
            http_client=FakeHttp(),
            session_provider=lambda: SimpleNamespace(connected=True),
            username_provider=lambda: "trader",
            reconnect_allowed_provider=lambda: True,
            background_runner=lambda job: job(),
            websocket_factory=FakeWebSocketClient,
        )
        coordinator.validate_and_connect("ts-01.ts.scjrdomain.com")

        self.assertEqual(len(instances), 1)
        self.assertTrue(instances[0].started)
        self.assertIs(coordinator.client, instances[0])
        self.assertEqual(coordinator.server_id, "node-1")
        self.assertEqual(occupied, ["conn-single-durable"])

    def test_stale_websocket_callbacks_cannot_reach_new_connection(self):
        instances = []

        class FakeWebSocketClient:
            @staticmethod
            def normalize_endpoint(endpoint, default_port=8900):
                return f"wss://{endpoint}/ws"

            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.connection_id = f"conn-{len(instances) + 1}"
                self.is_active = False
                instances.append(self)

            def start(self):
                self.is_active = True

            def stop(self, wait=True):
                self.is_active = False

        class FakeHttp:
            token = "token"

            @staticmethod
            def get(path):
                return 200, {"ok": True, "online": True, "server_id": "node-1"}

            @staticmethod
            def post(path, payload):
                return 200, {"ok": True}

        coordinator = TSConnectionCoordinator(
            http_client=FakeHttp(),
            session_provider=lambda: SimpleNamespace(connected=True),
            username_provider=lambda: "trader",
            reconnect_allowed_provider=lambda: True,
            background_runner=lambda job: job(),
            websocket_factory=FakeWebSocketClient,
        )
        received = []
        coordinator.message_received.connect(lambda generation, message: received.append(message))

        coordinator.validate_and_connect("ts-01.example.com")
        first_callback = instances[0].kwargs["on_message_callback"]
        coordinator.validate_and_connect("ts-02.example.com")
        second_callback = instances[1].kwargs["on_message_callback"]
        first_callback({"type": "OLD"})
        second_callback({"type": "CURRENT"})

        self.assertEqual(received, [{"type": "CURRENT"}])

    def test_main_window_rechecks_generation_when_queued_message_is_delivered(self):
        received = []
        window = SimpleNamespace(
            _se_generation=2,
            _init_ready=True,
            _handle_se_message_ui=received.append,
            _handle_init_se_message_ui=lambda message: None,
        )

        client_main_window.TradingTerminalQt._route_ts_message(
            window,
            1,
            {"type": "STALE"},
        )
        client_main_window.TradingTerminalQt._route_ts_message(
            window,
            2,
            {"type": "CURRENT"},
        )

        self.assertEqual(received, [{"type": "CURRENT"}])

    def test_stale_release_cannot_clear_new_connection_identity(self):
        release_jobs = []
        connection_number = [0]

        class FakeWebSocketClient:
            @staticmethod
            def normalize_endpoint(endpoint, default_port=8900):
                return f"wss://{endpoint}/ws"

            def __init__(self, **kwargs):
                connection_number[0] += 1
                self.connection_id = f"conn-{connection_number[0]}"

            def start(self):
                pass

            def stop(self, wait=True):
                pass

        class FakeHttp:
            token = "token"
            responses = iter(("node-1", "node-2"))

            @classmethod
            def get(cls, path):
                server_id = next(cls.responses)
                return 200, {"ok": True, "online": True, "server_id": server_id}

            @staticmethod
            def post(path, payload):
                return 200, {"ok": True}

        coordinator = TSConnectionCoordinator(
            http_client=FakeHttp(),
            session_provider=lambda: SimpleNamespace(connected=True),
            username_provider=lambda: "trader",
            reconnect_allowed_provider=lambda: True,
            background_runner=release_jobs.append,
            websocket_factory=FakeWebSocketClient,
        )
        coordinator.validate_and_connect("ts-01.example.com")
        coordinator.release(sync=False)
        coordinator.validate_and_connect("ts-02.example.com")
        release_jobs[0]()

        self.assertEqual(coordinator.server_id, "node-2")
        self.assertEqual(coordinator.connection_id, "conn-2")

    def test_reconnect_revalidates_same_node_before_reoccupying(self):
        server_id = ["node-1"]
        occupied = []

        class FakeWebSocketClient:
            @staticmethod
            def normalize_endpoint(endpoint, default_port=8900):
                return f"wss://{endpoint}/ws"

            def __init__(self, **kwargs):
                self.connection_id = "conn-initial"

            def start(self):
                pass

            def stop(self, wait=True):
                pass

        class FakeHttp:
            token = "token"

            @staticmethod
            def get(path):
                return 200, {
                    "ok": True,
                    "online": True,
                    "server_id": server_id[0],
                    "occupied_by": "trader",
                }

            @staticmethod
            def post(path, payload):
                if path.endswith("/occupy"):
                    occupied.append(payload["connection_id"])
                return 200, {"ok": True}

        coordinator = TSConnectionCoordinator(
            http_client=FakeHttp(),
            session_provider=lambda: SimpleNamespace(connected=True),
            username_provider=lambda: "trader",
            reconnect_allowed_provider=lambda: True,
            background_runner=lambda job: job(),
            websocket_factory=FakeWebSocketClient,
        )
        coordinator.validate_and_connect("ts-01.example.com")
        generation = coordinator.generation

        self.assertTrue(coordinator.prepare_reconnect(generation, 1, "conn-reconnect"))
        server_id[0] = "node-2"
        self.assertFalse(coordinator.prepare_reconnect(generation, 2, "conn-wrong-node"))
        self.assertEqual(occupied, ["conn-initial", "conn-reconnect"])

    def test_reconnect_auth_expiry_is_not_reduced_to_network_failure(self):
        class ExpiredHttp:
            token = "expired-token"

            @staticmethod
            def get(_path):
                return 401, {"ok": False, "code": "AUTH_EXPIRED", "online": False}

        coordinator = TSConnectionCoordinator(
            http_client=ExpiredHttp(),
            session_provider=lambda: SimpleNamespace(connected=True),
            username_provider=lambda: "trader",
            reconnect_allowed_provider=lambda: True,
            background_runner=lambda job: job(),
        )
        generation = coordinator._begin_attempt()
        coordinator._server_id = "node-1"

        with self.assertRaises(TSAuthenticationError) as ctx:
            coordinator.prepare_reconnect(generation, 1, "conn-expired")

        self.assertEqual(ctx.exception.code, "AUTH_EXPIRED")

    def test_stop_interrupts_retry_wait_without_extra_connection(self):
        reconnecting = threading.Event()
        attempts = []

        def on_state(state, _detail):
            if state == "reconnecting":
                reconnecting.set()

        client = TSWebSocketClient(
            ws_url="ws://127.0.0.1:1/ws",
            reconnect_enabled=True,
            on_reconnect_prepare_callback=lambda _attempt, _connection_id: True,
            on_state_callback=on_state,
        )

        async def fake_connect(connection_id):
            attempts.append(connection_id)
            return True

        client._connect_and_run = fake_connect
        client.start()
        self.assertTrue(reconnecting.wait(1.0))
        client.stop(wait=True, timeout=1.0)
        self.assertTrue(client.wait_until_stopped(1.0))
        self.assertEqual(len(attempts), 1)


class _FakeWebSocket:
    def __init__(self):
        self.sent = []
        self.closed = []

    async def send_json(self, payload):
        self.sent.append(payload)

    async def close(self, code=1000, reason=""):
        self.closed.append((code, reason))


class _ScriptedWebSocket(_FakeWebSocket):
    def __init__(self, messages):
        super().__init__()
        self.messages = list(messages)
        self.client = SimpleNamespace(host="127.0.0.1", port=12345)
        self.accepted = False

    async def accept(self):
        self.accepted = True

    async def receive_text(self):
        if self.messages:
            return self.messages.pop(0)
        raise ts_ws_server.WebSocketDisconnect()


class WebSocketAccessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ts_ws_server._connections.clear()
        ts_ws_server._send_locks.clear()
        ts_quote_provider._session_subscriptions.clear()
        ts_quote_provider._aggregated_symbols.clear()

    def tearDown(self):
        ts_ws_server._connections.clear()
        ts_ws_server._send_locks.clear()
        ts_quote_provider._session_subscriptions.clear()
        ts_quote_provider._aggregated_symbols.clear()

    async def test_new_connection_replaces_existing_node_connection(self):
        old = _FakeWebSocket()
        new = _FakeWebSocket()
        ts_ws_server._connections[old] = {"server_id": "node-1", "username": "user"}
        ts_ws_server._connections[new] = {"server_id": "node-1", "username": "user"}
        await ts_ws_server._replace_existing_node_connections(new, "user", "node-1")
        self.assertEqual(old.closed[0][0], ts_ws_server._FORCE_DISCONNECT_CODE)
        self.assertFalse(new.closed)

    async def test_client_auth_error_disables_reconnect_immediately(self):
        states = []

        class ClientSocket:
            def __init__(self):
                self.closed = False

            async def recv(self):
                return json.dumps({
                    "type": "ERROR",
                    "payload": {
                        "code": "AUTH_EXPIRED",
                        "message": "Authentication required",
                    },
                })

            async def close(self):
                self.closed = True

        client = TSWebSocketClient(
            ws_url="ws://127.0.0.1:8900/ws",
            reconnect_enabled=True,
            on_state_callback=lambda state, detail: states.append((state, detail)),
        )
        client._active = True
        client._connected = True
        client._conn_lost = asyncio.Event()
        ws = ClientSocket()

        await client._receive_loop(ws)

        self.assertFalse(client._active)
        self.assertFalse(client._reconnect_enabled)
        self.assertTrue(ws.closed)
        self.assertEqual(states[0][0], "auth_expired")
        self.assertEqual(states[0][1]["code"], "AUTH_EXPIRED")

    async def test_connect_propagates_physical_connection_id_to_sm_verification(self):
        captured = []
        connection_id = "conn-propagated-to-sm"
        ws = _ScriptedWebSocket([json.dumps({
            "type": "CONNECT",
            "payload": {
                "token": "client-token",
                "server_id": "node-1",
                "connection_id": connection_id,
                "trace_id": "trace-1",
            },
        })])
        original_validate = ts_ws_server._validate_client_token
        try:
            async def fake_validate(token, server_id="", recheck_username="", connection_id=""):
                captured.append((token, server_id, connection_id))
                return {
                    "valid": True,
                    "allowed": True,
                    "username": "user",
                    "server_id": "node-1",
                    "token_type": "client",
                }

            ts_ws_server._validate_client_token = fake_validate
            await ts_ws_server.handle_client_connection(ws)
        finally:
            ts_ws_server._validate_client_token = original_validate
            ts_ws_server._cancel_pending_releases("user", "node-1")

        self.assertTrue(ws.accepted)
        self.assertEqual(captured, [("client-token", "node-1", connection_id)])
        self.assertEqual(ws.sent[0]["type"], "CONNECT_ACK")

    async def test_revoked_token_closes_existing_connection(self):
        ws = _FakeWebSocket()
        ts_ws_server._connections[ws] = {
            "server_id": "node-1",
            "username": "user",
            "client_token": "expired-token",
            "connection_id": "conn-expired",
            "last_auth_check": 0,
        }
        original_validate = ts_ws_server._validate_client_token
        try:
            async def fake_validate(token, server_id="", recheck_username="", connection_id=""):
                return {"valid": False, "allowed": False, "reason": "auth_expired"}

            ts_ws_server._validate_client_token = fake_validate
            self.assertFalse(await ts_ws_server._revalidate_connection(ws))
            self.assertEqual(ws.sent[0]["payload"]["code"], "AUTH_EXPIRED")
            self.assertEqual(ws.closed[0][0], 4004)
        finally:
            ts_ws_server._validate_client_token = original_validate

    async def test_recreated_trader_id_rejects_old_connection_even_with_same_username(self):
        ws = _FakeWebSocket()
        original = {"auth": True, "server_id": "node", "session_id": "sid", "username": "trader",
                    "trader_id": 7, "last_auth_check": 0}
        response = {"valid": True, "allowed": True, "trader_id": 8, "username": "trader"}
        with (patch.dict(ts_ws_server._connections, {ws: original}, clear=True),
              patch.object(ts_ws_server, "_validate_client_token", AsyncMock(return_value=response))):
            self.assertFalse(await ts_ws_server._revalidate_connection(ws))
            self.assertFalse(original["auth"])
            self.assertEqual(ws.closed[0][0], 4004)

    async def test_ping_pong_does_not_wait_for_sm_revalidation(self):
        validation_calls = []
        ws = _ScriptedWebSocket([
            json.dumps({
                "type": "CONNECT",
                "payload": {
                    "token": "client-token",
                    "server_id": "node-1",
                    "connection_id": "conn-ping",
                },
            }),
            json.dumps({"type": "PING", "id": "ping-1", "payload": {}}),
        ])
        original_validate = ts_ws_server._validate_client_token
        try:
            async def fake_validate(token, server_id="", recheck_username="", connection_id=""):
                validation_calls.append((token, recheck_username))
                return {
                    "valid": True,
                    "allowed": True,
                    "username": "user",
                    "server_id": "node-1",
                    "token_type": "client",
                }

            ts_ws_server._validate_client_token = fake_validate
            await ts_ws_server.handle_client_connection(ws)
        finally:
            ts_ws_server._validate_client_token = original_validate
            ts_ws_server._cancel_pending_releases("user", "node-1")

        self.assertEqual(validation_calls, [("client-token", "")])
        self.assertEqual([message["type"] for message in ws.sent[:2]], ["CONNECT_ACK", "PONG"])

    async def test_background_auth_recheck_closes_expired_connection(self):
        ws = _FakeWebSocket()
        ts_ws_server._connections[ws] = {
            "server_id": "node-1",
            "username": "user",
            "client_token": "expired-token",
            "connection_id": "conn-background-expired",
            "last_auth_check": 0,
        }
        original_validate = ts_ws_server._validate_client_token
        original_interval = ts_ws_server._AUTH_RECHECK_INTERVAL
        try:
            async def fake_validate(token, server_id="", recheck_username="", connection_id=""):
                return {"valid": False, "allowed": False, "reason": "auth_expired"}

            ts_ws_server._validate_client_token = fake_validate
            ts_ws_server._AUTH_RECHECK_INTERVAL = 0.01
            await asyncio.wait_for(ts_ws_server._auth_recheck_loop(ws), timeout=0.2)
        finally:
            ts_ws_server._validate_client_token = original_validate
            ts_ws_server._AUTH_RECHECK_INTERVAL = original_interval
            ts_ws_server._connections.pop(ws, None)

        self.assertEqual(ws.sent[0]["payload"]["code"], "AUTH_EXPIRED")
        self.assertEqual(ws.closed[0][0], 4004)

    async def test_pending_disconnect_release_is_cancelled_by_reconnect(self):
        called = []
        original_notify = ts_ws_server._notify_sm_connection_closed
        original_grace = ts_ws_server._RELEASE_GRACE_SECONDS
        try:
            async def fake_notify(conn):
                called.append(conn["connection_id"])
                return True

            ts_ws_server._notify_sm_connection_closed = fake_notify
            ts_ws_server._RELEASE_GRACE_SECONDS = 0.05
            conn = {
                "session_id": "session-old",
                "username": "user",
                "server_id": "node-1",
                "client_token": "token",
                "connection_id": "conn-old",
                "token_type": "client",
            }
            ts_ws_server._cleanup_connection_artifacts(conn)
            ts_ws_server._cancel_pending_releases("user", "node-1")
            await asyncio.sleep(0.1)
            self.assertEqual(called, [])
            self.assertNotIn("conn-old", ts_ws_server._pending_release_tasks)
        finally:
            ts_ws_server._notify_sm_connection_closed = original_notify
            ts_ws_server._RELEASE_GRACE_SECONDS = original_grace

    async def test_quotes_do_not_require_runtime_broker_login_gate(self):
        original_connected = ts_quote_provider.ensure_broker_connected
        original_current = ts_quote_provider.get_current_broker
        subscribed = []

        class FakeBroker:
            @staticmethod
            def capabilities():
                return {"quotes": True}

            async def is_connected(self):
                return True

            async def subscribe_quotes(self, symbols):
                subscribed.append(list(symbols))

        try:
            async def fake_connected():
                return True

            ts_quote_provider.ensure_broker_connected = fake_connected
            ts_quote_provider.get_current_broker = lambda: FakeBroker()
            response = await ts_ws_server._handle_quote_subscribe(
                {"id": "q1", "payload": {"action": "subscribe", "symbols": ["AAPL"]}},
                "session-1",
                "trace-1",
                {"username": "user", "server_id": "node-1"},
            )
            self.assertTrue(response["payload"]["success"])
            self.assertEqual(response["payload"]["subscribed"], ["AAPL"])
            self.assertEqual(subscribed, [["AAPL"]])
        finally:
            ts_quote_provider.ensure_broker_connected = original_connected
            ts_quote_provider.get_current_broker = original_current

    async def test_force_quote_refresh_returns_confirmed_quote_for_existing_subscription(self):
        original_connected = ts_quote_provider.ensure_broker_connected
        original_current = ts_quote_provider.get_current_broker

        class FakeBroker:
            @staticmethod
            def capabilities():
                return {"quotes": True}

            @staticmethod
            async def is_connected():
                return True

            @staticmethod
            async def subscribe_quotes(_symbols):
                raise AssertionError("existing subscription must not be recreated")

            @staticmethod
            async def refresh_quote(symbol, price_source, timeout=5.0):
                return {
                    "symbol": symbol,
                    "bid": 99.90,
                    "ask": 100.00,
                    "last": 99.95,
                    "confirmed_source": price_source,
                }

        broker = FakeBroker()
        ts_quote_provider._session_subscriptions["session-refresh"].add("AAPL")
        ts_quote_provider._aggregated_symbols.add("AAPL")
        try:
            async def fake_connected():
                return True

            ts_quote_provider.ensure_broker_connected = fake_connected
            ts_quote_provider.get_current_broker = lambda: broker
            response = await ts_ws_server._handle_quote_subscribe(
                {
                    "id": "q-refresh",
                    "payload": {
                        "action": "subscribe",
                        "symbols": ["AAPL"],
                        "force_refresh": True,
                        "price_source": "ask",
                        "timeout_ms": 5000,
                    },
                },
                "session-refresh",
            )
        finally:
            ts_quote_provider.ensure_broker_connected = original_connected
            ts_quote_provider.get_current_broker = original_current

        self.assertTrue(response["payload"]["success"])
        self.assertTrue(response["payload"]["quote_confirmed"])
        self.assertEqual(response["payload"]["quote"]["ask"], 100.00)

    async def test_force_quote_refresh_timeout_does_not_report_quote_confirmed(self):
        original_connected = ts_quote_provider.ensure_broker_connected
        original_current = ts_quote_provider.get_current_broker

        class FakeBroker:
            @staticmethod
            def capabilities():
                return {"quotes": True}

            @staticmethod
            async def is_connected():
                return True

            @staticmethod
            async def refresh_quote(_symbol, _price_source, timeout=5.0):
                await asyncio.sleep(timeout + 0.05)

        broker = FakeBroker()
        ts_quote_provider._session_subscriptions["session-timeout"].add("AAPL")
        ts_quote_provider._aggregated_symbols.add("AAPL")
        try:
            async def fake_connected():
                return True

            ts_quote_provider.ensure_broker_connected = fake_connected
            ts_quote_provider.get_current_broker = lambda: broker
            response = await ts_ws_server._handle_quote_subscribe(
                {
                    "id": "q-timeout",
                    "payload": {
                        "action": "subscribe",
                        "symbols": ["AAPL"],
                        "force_refresh": True,
                        "price_source": "bid",
                        "timeout_ms": 100,
                    },
                },
                "session-timeout",
            )
        finally:
            ts_quote_provider.ensure_broker_connected = original_connected
            ts_quote_provider.get_current_broker = original_current

        self.assertFalse(response["payload"]["success"])
        self.assertFalse(response["payload"]["quote_confirmed"])
        self.assertEqual(response["payload"]["code"], "QUOTE_REFRESH_TIMEOUT")

    async def test_quote_ack_includes_symbol_specific_order_options(self):
        original_connected = ts_quote_provider.ensure_broker_connected
        original_current = ts_quote_provider.get_current_broker

        class FakeBroker:
            @staticmethod
            def capabilities():
                return {"quotes": True}

            @staticmethod
            async def is_connected():
                return True

            @staticmethod
            async def subscribe_quotes(_symbols):
                return None

            @staticmethod
            async def get_symbol_order_options(symbol):
                return {
                    "symbol": symbol,
                    "default_route": "smart",
                    "routes": ["smart", "arca", "ARCA"],
                    "route_editable": True,
                    "hidden_order": True,
                    "routes_validated": True,
                    "supported_tifs": ["Day", "IOC"],
                }

        broker = FakeBroker()
        try:
            async def fake_connected():
                return True

            ts_quote_provider.ensure_broker_connected = fake_connected
            ts_quote_provider.get_current_broker = lambda: broker
            response = await ts_ws_server._handle_quote_subscribe(
                {"id": "q2", "payload": {"action": "subscribe", "symbols": ["aapl"]}},
                "session-2",
                "trace-2",
                {"username": "user", "server_id": "node-1"},
            )
        finally:
            ts_quote_provider.ensure_broker_connected = original_connected
            ts_quote_provider.get_current_broker = original_current

        options = response["payload"]["symbol_order_options"]["AAPL"]
        self.assertEqual(options["routes"], ["SMART", "ARCA"])
        self.assertTrue(options["routes_validated"])
        self.assertTrue(options["hidden_order"])
        self.assertEqual(options["supported_tifs"], ["Day", "IOC"])

    async def test_quote_subscriptions_are_restored_on_reconnected_broker(self):
        restored = []

        class FakeBroker:
            @staticmethod
            def capabilities():
                return {"quotes": True}

            async def is_connected(self):
                return True

            async def subscribe_quotes(self, symbols):
                restored.append(list(symbols))

        ts_quote_provider._session_subscriptions["session-1"].update({"MSFT", "AAPL"})
        ts_quote_provider._aggregated_symbols.update({"MSFT", "AAPL"})
        result = await ts_quote_provider.restore_subscriptions(FakeBroker())

        self.assertTrue(result["success"])
        self.assertEqual(result["restored"], ["AAPL", "MSFT"])
        self.assertEqual(restored, [["AAPL", "MSFT"]])

    async def test_ts_managed_broker_allows_position_query_without_runtime_login(self):
        original_connected = ts_trading_svc.ensure_broker_connected
        original_current = ts_trading_svc.get_current_broker

        class FakeBroker:
            @staticmethod
            def capabilities():
                return {"positions": True}

            async def get_positions(self, filters=None):
                return [{"symbol": "AAPL", "quantity": 1}]

        try:
            async def fake_connected():
                return True

            ts_trading_svc.ensure_broker_connected = fake_connected
            ts_trading_svc.get_current_broker = lambda: FakeBroker()
            positions = await ts_trading_svc.get_positions(
                username="client-user",
                server_id="node-1",
                session_id="session-1",
            )
            self.assertTrue(positions["success"])
            self.assertEqual(positions["positions"][0]["symbol"], "AAPL")
        finally:
            ts_trading_svc.ensure_broker_connected = original_connected
            ts_trading_svc.get_current_broker = original_current

    async def test_unified_ws_handlers_drive_ib_order_query_and_cancel_lifecycle(self):
        class FakeIBBroker:
            broker_type = "interactive_brokers"

            def __init__(self):
                self.placed = []
                self.cancelled = []
                self.queried = []

            @staticmethod
            def effective_capabilities():
                return {
                    "orders": True,
                    "cancel_order": True,
                    "order_query": True,
                }

            async def place_order(self, params):
                self.placed.append(dict(params))
                return {"order_id": "701", "status": "Live"}

            async def get_orders(self, mode="live"):
                self.queried.append(mode)
                return [
                    {
                        "id": "701",
                        "symbol": "AAPL",
                        "action": "Buy to Open",
                        "qty": "2",
                        "price": "190.00",
                        "status": "Live",
                        "type": "LIMIT",
                        "tif": "GTC_EXT",
                    }
                ]

            async def cancel_order(self, order_id):
                self.cancelled.append(order_id)
                return {"success": True, "order_id": order_id, "status": "Cancelled"}

        broker = FakeIBBroker()
        connection = {"username": "client-user", "server_id": "ib-node", "trader_id": 72}
        with (
            patch.object(ts_trading_svc, "ensure_broker_connected", AsyncMock(return_value=True)),
            patch.object(ts_trading_svc, "get_current_broker", return_value=broker),
            patch.object(ts_trading_svc, "_ORDER_RECENT", {}),
        ):
            submitted = await ts_ws_server._handle_order_submit(
                {
                    "id": "submit-1",
                    "payload": {
                        "symbol": "aapl",
                        "_trader_id": 999,
                        "qty": 2,
                        "price": 190,
                        "action": "Buy to Open",
                        "order_type": "limit",
                        "tif": "GTC_EXT",
                    },
                },
                "session-1",
                "trace-submit",
                connection,
            )
            queried = await ts_ws_server._handle_order_query(
                {"id": "query-1", "payload": {"mode": "all"}},
                "session-1",
                "trace-query",
                connection,
            )
            cancelled = await ts_ws_server._handle_order_cancel(
                {"id": "cancel-1", "payload": {"order_id": "701"}},
                "session-1",
                "trace-cancel",
                connection,
            )

        self.assertEqual(submitted["type"], "ORDER_RESPONSE")
        self.assertTrue(submitted["payload"]["success"])
        self.assertEqual(submitted["payload"]["order_id"], "701")
        self.assertEqual(
            broker.placed,
            [
                {
                    "symbol": "AAPL",
                    "action": "Buy to Open",
                    "_trader_id": 72,
                    "qty": 2,
                    "price": 190.0,
                    "order_type": "limit",
                    "tif": "GTC_EXT",
                }
            ],
        )
        self.assertEqual(queried["type"], "ORDER_LIST_RESPONSE")
        self.assertTrue(queried["payload"]["success"])
        self.assertEqual(queried["payload"]["orders"][0]["id"], "701")
        self.assertEqual(broker.queried, ["all"])
        self.assertEqual(cancelled["type"], "ORDER_CANCEL_RESPONSE")
        self.assertTrue(cancelled["payload"]["success"])
        self.assertEqual(broker.cancelled, ["701"])

    async def test_broker_status_is_real_and_runtime_login_messages_are_removed(self):
        original_status = ts_ws_server._MESSAGE_HANDLERS["BROKER_STATUS_QUERY"]
        try:
            response = await original_status(
                {"id": "status-1", "payload": {}},
                "session-2",
                "trace-2",
                {"username": "client-user", "server_id": "node-1"},
            )
            self.assertTrue(response["payload"]["success"])
            self.assertIn("broker_detail", response["payload"])
            self.assertNotIn("BROKER_LOGIN", ts_ws_server._MESSAGE_HANDLERS)
            self.assertNotIn("BROKER_LOGOUT", ts_ws_server._MESSAGE_HANDLERS)
        finally:
            self.assertIs(ts_ws_server._MESSAGE_HANDLERS["BROKER_STATUS_QUERY"], original_status)

    async def test_broker_rejection_is_returned_as_failed_order_submission(self):
        original_connected = ts_trading_svc.ensure_broker_connected
        original_current = ts_trading_svc.get_current_broker

        class RejectingBroker:
            broker_type = "tastytrade"

            @staticmethod
            def effective_capabilities():
                return {"orders": True}

            @staticmethod
            async def place_order(params):
                return {
                    "success": False,
                    "code": "TT_PRICE_REJECTED",
                    "order_id": "7",
                    "status": "Rejected",
                    "status_message": "tastytrade price outside allowed range",
                }

        try:
            async def fake_connected():
                return True

            ts_trading_svc.ensure_broker_connected = fake_connected
            ts_trading_svc.get_current_broker = lambda: RejectingBroker()
            result = await ts_trading_svc.place_order(
                {
                    "symbol": "AAPL",
                    "action": "Buy to Open",
                    "qty": 1,
                    "price": 100,
                    "order_type": "limit",
                    "tif": "Day",
                },
                username="client-user",
                server_id="node-1",
                session_id="session-1",
            )

            self.assertFalse(result["success"])
            self.assertEqual(result["code"], "ORDER_REJECTED")
            self.assertEqual(result["error_code"], "ORDER_REJECTED")
            self.assertEqual(result["message"], "订单价格超出允许范围")
            self.assertNotIn("tastytrade", str(result).lower())
        finally:
            ts_trading_svc.ensure_broker_connected = original_connected
            ts_trading_svc.get_current_broker = original_current

    async def test_read_only_capabilities_reject_order_and_cancel(self):
        original_connected = ts_trading_svc.ensure_broker_connected
        original_current = ts_trading_svc.get_current_broker

        class ReadOnlyBroker:
            broker_type = "tastytrade"

            @staticmethod
            def effective_capabilities():
                return {"orders": False, "cancel_order": False}

        try:
            async def fake_connected():
                return True

            ts_trading_svc.ensure_broker_connected = fake_connected
            ts_trading_svc.get_current_broker = lambda: ReadOnlyBroker()
            order = await ts_trading_svc.place_order(
                {"symbol": "AAPL", "action": "Buy to Open", "qty": 1, "price": 100, "order_type": "limit", "tif": "Day"},
                username="client-user",
                server_id="node-1",
                session_id="session-1",
            )
            cancel = await ts_trading_svc.cancel_order(
                "order-1",
                username="client-user",
                server_id="node-1",
                session_id="session-1",
            )
            self.assertEqual(order["code"], "ORDER_NOT_SUPPORTED")
            self.assertEqual(cancel["code"], "ORDER_CANCEL_NOT_SUPPORTED")
        finally:
            ts_trading_svc.ensure_broker_connected = original_connected
            ts_trading_svc.get_current_broker = original_current


class AdminManagementTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        database._DB_PATH = str(Path(self.temp_dir.name) / "admin.db")
        database.init_db()
        node_state.manager._states.clear()
        sm_config.active_client_tokens.clear()
        sm_main._admin_sessions.clear()
        self.client = TestClient(sm_main.app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        node_state.manager._states.clear()
        sm_config.active_client_tokens.clear()
        sm_main._admin_sessions.clear()
        self.temp_dir.cleanup()

    def test_bootstrap_super_admin_is_created_once_without_password_reset(self):
        initial = database.verify_web_admin("admin", "admin123")
        self.assertIsNotNone(initial)

        changed, message = database.update_super_admin_password(
            initial["id"],
            "admin123",
            "changed-admin-password",
        )
        self.assertTrue(changed, message)

        database.init_db()
        self.assertIsNone(database.verify_web_admin("admin", "admin123"))
        self.assertIsNotNone(database.verify_web_admin("admin", "changed-admin-password"))

    def test_admin_login_domain_import_and_account_lifecycle(self):
        login = self.client.post(
            "/admin/login",
            data={"username": "admin", "password": "admin123"},
            follow_redirects=False,
        )
        self.assertEqual(login.status_code, 302)
        self.assertEqual(login.headers["location"], "/admin/dashboard")
        dashboard = self.client.get("/admin/dashboard")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn("domain-pool-body", dashboard.text)
        self.assertIn("deleteDomainEntry", dashboard.text)
        self.assertNotIn("初始化20个", dashboard.text)

        generated = self.client.post(
            "/api/domain-pool/import",
            json={"count": 20, "start": 1},
        ).json()
        self.assertFalse(generated["ok"])

        imported = self.client.post(
            "/api/domain-pool/import",
            json={
                "domains": "，".join([
                    "ts-01.ts.scjrdomain.com",
                    "ts-02.ts.scjrdomain.com",
                ]) + "\n" + "\n".join(
                    f"ts-{index:02d}.ts.scjrdomain.com"
                    for index in range(3, 21)
                ),
            },
        ).json()
        self.assertTrue(imported["ok"])
        self.assertEqual(imported["inserted"], 20)

        last_domain = database.list_ts_domain_pool(
            page=1,
            page_size=20,
        )["items"][-1]
        deleted = self.client.post(
            f"/api/domain-pool/{last_domain['id']}/delete"
        ).json()
        self.assertTrue(deleted["ok"], deleted)
        self.assertEqual(database.list_ts_domain_pool()["total"], 19)

        created = self.client.post("/api/accounts/create", json={
            "username": "managed-trader",
            "password": "pw",
            "role": "trader",
            "se_address": "wss://ts-01.ts.scjrdomain.com/ws",
            "broker_tag": "TT",
            "description": "integration",
        }).json()
        self.assertTrue(created["ok"], created)

        client_login = self.client.post("/auth/login", json={
            "username": "managed-trader",
            "password": "pw",
            "force": False,
        }).json()
        self.assertEqual(
            client_login["se_address"],
            "wss://ts-01.ts.scjrdomain.com/ws",
        )
        token = client_login["token"]

        suspended = self.client.post(
            f"/api/accounts/{created['data']['id']}/suspend"
        ).json()
        self.assertTrue(suspended["ok"])
        self.assertEqual(auth.get_client_username(token), "")
        denied = self.client.post("/auth/login", json={
            "username": "managed-trader",
            "password": "pw",
            "force": False,
        })
        self.assertEqual(denied.status_code, 401)

    def test_super_admin_can_manage_dns_config_without_secret_leakage(self):
        login = self.client.post(
            "/admin/login",
            data={"username": "admin", "password": "admin123"},
            follow_redirects=False,
        )
        self.assertEqual(login.status_code, 302)
        dashboard = self.client.get("/admin/dashboard")
        self.assertIn("dns-config-panel", dashboard.text)
        self.assertIn("showDnsConfigImport", dashboard.text)
        self.assertIn("parseDnsCredentialImport", dashboard.text)
        self.assertIn("/api/domain-pool/dns-config/test-candidate", dashboard.text)
        self.assertNotIn("/api/domain-pool/dns-config/import", dashboard.text)
        self.assertNotIn("if(!await saveDnsConfig(null,true))", dashboard.text)
        for removed_id in (
            "dns-mode", "dns-record-line", "dns-root-domain",
            "dns-domain-suffix", "dns-ttl", "dns-cooldown",
            "dns-clear-secret",
        ):
            self.assertNotIn(f'id="{removed_id}"', dashboard.text)

        saved = self.client.put("/api/domain-pool/dns-config", json={
            "secret_id": "AKID-api-secret",
            "secret_key": "api-secret-key",
        }).json()
        self.assertTrue(saved["ok"], saved)
        self.assertNotIn("secret_key", saved["data"])
        self.assertNotIn("root_domain", saved["data"])
        self.assertNotIn("domain_suffix", saved["data"])
        self.assertNotIn("ttl", saved["data"])
        self.assertNotEqual(saved["data"]["secret_id_masked"], "AKID-api-secret")

        preserved = self.client.put("/api/domain-pool/dns-config", json={
            "secret_id": "",
            "secret_key": "",
        }).json()
        self.assertTrue(preserved["ok"], preserved)
        stored = database.get_dns_provider_config()
        self.assertEqual(stored["secret_id"], "AKID-api-secret")
        self.assertEqual(stored["secret_key"], "api-secret-key")
        self.assertEqual(stored["ttl"], 600)
        self.assertEqual(stored["cooldown_seconds"], 0)
        self.assertEqual(stored["domain_suffix"], "")

        tested = self.client.post("/api/domain-pool/dns-config/test").json()
        self.assertTrue(tested["ok"], tested)
        self.assertTrue(tested["config"]["verified"])

        listed = self.client.get("/api/domain-pool/list?page=1").json()
        self.assertEqual(listed["dns_mode"], "mock")
        self.assertTrue(listed["dns_config_status"]["verified"])

        audit_text = json.dumps(
            database.get_audit_logs(limit=20, days=7),
            ensure_ascii=False,
        )
        self.assertNotIn("api-secret-key", audit_text)

    def test_candidate_permission_api_does_not_save_and_does_not_block_save(self):
        login = self.client.post(
            "/admin/login",
            data={"username": "admin", "password": "admin123"},
            follow_redirects=False,
        )
        self.assertEqual(login.status_code, 302)
        if not database.get_dns_provider_config():
            sm_main.dns_config_service.get_runtime_config()
        before = database.get_dns_provider_config()
        failed_result = {
            "ok": False,
            "error": "ModifyRecord denied",
            "test_domain": "dnspod-check-api.scjrdomain.com",
            "steps": [{
                "key": "modify",
                "label": "修改权限",
                "status": "failed",
                "detail": "ModifyRecord denied",
            }],
            "cleanup_ok": True,
            "residual_record": False,
            "record_id": "",
            "persisted": False,
        }
        with patch.object(
            sm_main.dns_config_service,
            "test_candidate_permissions",
            return_value=failed_result,
        ):
            tested = self.client.post(
                "/api/domain-pool/dns-config/test-candidate",
                json={
                    "secret_id": "AKID-candidate-api",
                    "secret_key": "candidate-api-key",
                },
            ).json()
        self.assertFalse(tested["ok"])
        self.assertFalse(tested["persisted"])
        self.assertEqual(before, database.get_dns_provider_config())
        self.assertNotIn("candidate-api-key", json.dumps(tested, ensure_ascii=False))

        saved = self.client.put("/api/domain-pool/dns-config", json={
            "secret_id": "AKID-after-test",
            "secret_key": "after-test-key",
        }).json()
        self.assertTrue(saved["ok"], saved)

        audit_text = json.dumps(
            database.get_audit_logs(limit=20, days=7),
            ensure_ascii=False,
        )
        self.assertNotIn("candidate-api-key", audit_text)

    def test_regular_admin_cannot_read_or_change_dns_credentials(self):
        database.create_account("operator", "pw", role="admin")
        login = self.client.post(
            "/admin/login",
            data={"username": "operator", "password": "pw"},
            follow_redirects=False,
        )
        self.assertEqual(login.status_code, 302)
        dashboard = self.client.get("/admin/dashboard")
        self.assertNotIn("id=\"dns-config-panel\"", dashboard.text)

        read = self.client.get("/api/domain-pool/dns-config").json()
        self.assertFalse(read["ok"])
        update = self.client.put(
            "/api/domain-pool/dns-config",
            json={"secret_id": "x", "secret_key": "y"},
        ).json()
        self.assertFalse(update["ok"])
        tested = self.client.post("/api/domain-pool/dns-config/test").json()
        self.assertFalse(tested["ok"])
        candidate = self.client.post(
            "/api/domain-pool/dns-config/test-candidate",
            json={
                "secret_id": "x",
                "secret_key": "y",
            },
        ).json()
        self.assertFalse(candidate["ok"])


if __name__ == "__main__":
    unittest.main()
