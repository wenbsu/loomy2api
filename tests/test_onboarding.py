"""Onboarding task claiming tests."""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from loomy2api.onboarding import (
    AUTH_ERROR_CODE,
    BAD_REQUEST_CODE,
    ONBOARDING_TOTAL,
    TASK_POINTS,
    OnboardingError,
    claim_all,
    claim_for_account,
    complete_task,
    compute_earned,
    fetch_tasks,
    normalize_tasks,
)


class FakeGateway:
    def __init__(self, tasks=None, *, server_earned=0, replay=False,
                 auth_error_on=None, fetch_auth_error=False):
        self.tasks = dict(tasks or {})
        self.server_earned = server_earned
        self.replay = replay
        self.auth_error_on = auth_error_on
        self.fetch_auth_error = fetch_auth_error
        self.calls = []
        self.complete_calls = []

    def call(self, session, suffix, payload, method="POST"):
        self.calls.append((session, suffix, dict(payload or {}), method))
        if suffix == "onboarding/tasks":
            if self.fetch_auth_error:
                body = {
                    "code": AUTH_ERROR_CODE,
                    "desc": "session expired",
                    "data": None,
                }
            else:
                body = {
                    "code": "000000",
                    "desc": "ok",
                    "data": {
                        "tasks": dict(self.tasks),
                        "earned": self.server_earned,
                        "total": ONBOARDING_TOTAL,
                    },
                }
        elif suffix == "onboarding/tasks/complete":
            key = str((payload or {}).get("key") or "")
            self.complete_calls.append(key)
            if key == self.auth_error_on:
                body = {
                    "code": AUTH_ERROR_CODE,
                    "desc": "session expired",
                    "data": None,
                }
            else:
                already = self.tasks.get(key) is True or self.replay
                self.tasks[key] = True
                body = {
                    "code": "000000",
                    "desc": "ok",
                    "data": {"alreadyCompleted": already, "balance": 321},
                }
        else:
            raise AssertionError(f"unexpected upstream path: {suffix}")
        return 200, {}, json.dumps(body).encode("utf-8")


class FakePool:
    def __init__(self, gateway):
        self.gateway = gateway
        self.ensured = []
        self.refreshed = []
        self.saves = 0

    def ensure_session(self, account):
        self.ensured.append(account)
        return account

    def refresh_quota(self, account):
        self.refreshed.append(account)
        return account

    def save(self):
        self.saves += 1


class TestOnboardingHelpers(unittest.TestCase):
    def test_task_points_total_is_ten_thousand(self):
        self.assertEqual(sum(TASK_POINTS.values()), ONBOARDING_TOTAL)

    def test_compute_earned_uses_local_table_and_ignores_unknown_keys(self):
        tasks = {
            "first_message": True,
            "pick_skill": 1,
            "unknown_task": True,
        }
        self.assertEqual(compute_earned(tasks), 500)

    def test_normalize_tasks_fills_missing_and_coerces_to_bool(self):
        normalized = normalize_tasks({
            "first_message": True,
            "pick_skill": 1,
            "generate_ppt": "yes",
            "unknown_task": True,
        })
        self.assertEqual(set(normalized), set(TASK_POINTS))
        self.assertTrue(normalized["first_message"])
        self.assertFalse(normalized["pick_skill"])
        self.assertFalse(normalized["generate_ppt"])
        self.assertNotIn("unknown_task", normalized)

    def test_fetch_tasks_recomputes_earned_and_uses_get(self):
        gateway = FakeGateway(
            {"first_message": True, "unknown_task": True},
            server_earned=99999,
        )
        state = fetch_tasks(gateway, "s1")
        self.assertEqual(state["earned"], 500)
        self.assertEqual(state["total"], ONBOARDING_TOTAL)
        self.assertEqual(gateway.calls[0][1:], ("onboarding/tasks", {}, "GET"))

    def test_complete_task_replay_counts_as_success(self):
        gateway = FakeGateway({"first_message": True})
        result = complete_task(gateway, "s1", "first_message")
        self.assertTrue(result["already_completed"])
        self.assertEqual(result["points"], 500)
        self.assertEqual(result["balance"], 321)

    def test_complete_task_rejects_unknown_key_without_upstream_call(self):
        gateway = FakeGateway()
        with self.assertRaises(OnboardingError) as ctx:
            complete_task(gateway, "s1", "not_a_task")
        self.assertEqual(ctx.exception.code, BAD_REQUEST_CODE)
        self.assertEqual(gateway.calls, [])

    def test_claim_all_skips_completed_tasks(self):
        gateway = FakeGateway({"first_message": True, "pick_skill": True})
        result = claim_all(gateway, "s1")
        self.assertEqual(result["skipped"], ["first_message", "pick_skill"])
        self.assertNotIn("first_message", gateway.complete_calls)
        self.assertNotIn("pick_skill", gateway.complete_calls)
        self.assertEqual(len(result["claimed"]), 6)
        self.assertEqual(result["claimed_points"], 8500)
        self.assertEqual(result["earned"], ONBOARDING_TOTAL)

    def test_claim_all_counts_idempotent_replays(self):
        gateway = FakeGateway(replay=True)
        result = claim_all(gateway, "s1")
        self.assertEqual(len(result["claimed"]), 8)
        self.assertTrue(all(item["already_completed"] for item in result["claimed"]))
        self.assertEqual(result["claimed_points"], ONBOARDING_TOTAL)

    def test_claim_all_stops_immediately_on_auth_failure(self):
        gateway = FakeGateway(auth_error_on="first_message")
        result = claim_all(gateway, "s1")
        self.assertEqual(result["claimed"], [])
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(result["failed"][0]["code"], AUTH_ERROR_CODE)
        self.assertEqual(gateway.complete_calls, ["first_message"])

    def test_claim_for_account_refreshes_quota_and_saves(self):
        gateway = FakeGateway()
        pool = FakePool(gateway)
        account = SimpleNamespace(name="a", session="s1")
        messages = []

        result = claim_for_account(pool, account, log=messages.append)

        self.assertTrue(result["ok"])
        self.assertEqual(result["claimed_points"], ONBOARDING_TOTAL)
        self.assertEqual(pool.ensured, [account])
        self.assertEqual(pool.refreshed, [account])
        self.assertEqual(pool.saves, 1)
        self.assertTrue(messages)

    def test_claim_for_account_returns_auth_failure_without_saving(self):
        gateway = FakeGateway(fetch_auth_error=True)
        pool = FakePool(gateway)
        account = SimpleNamespace(name="a", session="s1")

        result = claim_for_account(pool, account)

        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], AUTH_ERROR_CODE)
        self.assertEqual(pool.refreshed, [])
        self.assertEqual(pool.saves, 0)


if __name__ == "__main__":
    unittest.main()
