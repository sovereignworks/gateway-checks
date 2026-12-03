"""Adversarial tests for cross-family review verification.

Run:
    python3 -W error -m unittest discover -s checks -t . -p "test_*.py"

Security assertions intentionally fail against vulnerable implementations.
"""

import contextlib
import io
import json
import os
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

from . import review_check


REPO = "sovereignworks/gateway-checks"
HEAD_SHA = "a" * 40
TOKEN = "[REDACTED]"
APP_ID = 6029924
CHECK_NAME = "review/cross-family"


def make_run(run_id=100, **changes):
    run = {
        "id": run_id,
        "app": {"id": APP_ID},
        "name": CHECK_NAME,
        "head_sha": HEAD_SHA,
        "status": "completed",
        "conclusion": "success",
    }
    run.update(changes)
    return run


def payload(runs, total_count=None):
    if total_count is None:
        total_count = len(runs)
    return json.dumps(
        {"check_runs": runs, "total_count": total_count}
    ).encode("utf-8")


class ReviewCheckTests(unittest.TestCase):
    def verify(self, runs, **changes):
        options = {
            "repo": REPO,
            "head_sha": HEAD_SHA,
            "token": TOKEN,
            "opener": mock.Mock(return_value=payload(runs)),
        }
        options.update(changes)
        return review_check.verify_review_check(**options)

    def run_cli(self, opener=None, token=TOKEN):
        stdout = io.StringIO()
        stderr = io.StringIO()
        environment = {} if token is None else {"GH_TOKEN": token}
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, environment, clear=True))
            builder = stack.enter_context(
                mock.patch.object(
                    review_check.urllib.request,
                    "build_opener",
                    return_value=opener,
                )
            )
            stack.enter_context(contextlib.redirect_stdout(stdout))
            stack.enter_context(contextlib.redirect_stderr(stderr))
            code = review_check.main([REPO, HEAD_SHA])
        return code, stdout.getvalue(), stderr.getvalue(), builder

    def assert_no_token(self, *values):
        for value in values:
            self.assertNotIn(TOKEN, str(value))

    def test_green_happy_path(self):
        opener = mock.Mock(return_value=payload([make_run()]))
        result = self.verify([], opener=opener)
        self.assertEqual(
            result,
            {
                "ok": True,
                "repo": REPO,
                "head_sha": HEAD_SHA,
                "check_run_id": 100,
                "app_id": APP_ID,
                "name": CHECK_NAME,
                "status": "completed",
                "conclusion": "success",
            },
        )
        opener.assert_called_once()
        request = opener.call_args.args[0]
        parsed = urllib.parse.urlparse(request.full_url)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "api.github.com")
        self.assertEqual(
            parsed.path, f"/repos/{REPO}/commits/{HEAD_SHA}/check-runs"
        )
        query = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(query["check_name"], [CHECK_NAME])
        self.assertEqual(query["per_page"], ["100"])
        self.assertEqual(query["page"], ["1"])
        self.assertEqual(request.get_header("Authorization"), f"Bearer {TOKEN}")

    def test_missing_run_fails_without_status_fallback(self):
        opener = mock.Mock(return_value=payload([]))
        with self.assertRaises(review_check.ReviewCheckError):
            self.verify([], opener=opener)
        opener.assert_called_once()
        self.assertIn("/check-runs?", opener.call_args.args[0].full_url)

    def test_wrong_app_id(self):
        for app_id in (6036481, None, True, float(APP_ID), str(APP_ID)):
            with self.subTest(app_id=app_id):
                with self.assertRaises(review_check.ReviewCheckError):
                    self.verify([make_run(app={"id": app_id})])

    def test_wrong_head_or_name(self):
        for changes in (
            {"head_sha": "b" * 40},
            {"name": "review/other"},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(review_check.ReviewCheckError):
                    self.verify([make_run(**changes)])

    def test_newer_failure_or_pending_overrides_success(self):
        for status, conclusion in (
            ("completed", "failure"),
            ("in_progress", None),
        ):
            newer = make_run(200, status=status, conclusion=conclusion)
            for runs in ([make_run(100), newer], [newer, make_run(100)]):
                with self.subTest(status=status, first_id=runs[0]["id"]):
                    with self.assertRaises(review_check.ReviewCheckError):
                        self.verify(runs)

    def test_newer_success_overrides_failure(self):
        older = make_run(100, conclusion="failure")
        newer = make_run(200)
        for runs in ([older, newer], [newer, older]):
            with self.subTest(first_id=runs[0]["id"]):
                self.assertEqual(self.verify(runs)["check_run_id"], 200)

    def test_multiple_pages(self):
        unrelated = [
            make_run(i + 1, app={"id": 6036481}) for i in range(100)
        ]
        opener = mock.Mock(
            side_effect=[
                payload(unrelated, 101),
                payload([make_run(200)], 101),
            ]
        )
        self.assertEqual(
            self.verify([], opener=opener)["check_run_id"], 200
        )
        self.assertEqual(opener.call_count, 2)
        pages = [
            urllib.parse.parse_qs(
                urllib.parse.urlparse(call.args[0].full_url).query
            )["page"]
            for call in opener.call_args_list
        ]
        self.assertEqual(pages, [["1"], ["2"]])

    def test_pagination_limit_must_not_accept_partial_history(self):
        calls = []

        def opener(request):
            page = int(
                urllib.parse.parse_qs(
                    urllib.parse.urlparse(request.full_url).query
                )["page"][0]
            )
            calls.append(page)
            if page <= 10:
                runs = [
                    make_run(
                        (page - 1) * 100 + i + 1,
                        app={"id": 6036481},
                    )
                    for i in range(100)
                ]
                if page == 1:
                    runs[0] = make_run(1)
                return payload(runs, 1001)
            if page == 11:
                return payload([make_run(1001, conclusion="failure")], 1001)
            raise AssertionError("Unexpected pagination request")

        with self.assertRaises(review_check.ReviewCheckError):
            self.verify([], opener=opener)
        self.assertTrue(calls)

    def test_redirect_handler_refuses_redirects(self):
        request = urllib.request.Request(
            "https://api.github.com/check-runs",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        handler = review_check._NoRedirect()
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                with io.BytesIO(b"") as response:
                    with self.assertRaises(urllib.error.HTTPError) as caught:
                        handler.redirect_request(
                            request,
                            response,
                            code,
                            "redirect",
                            {},
                            "https://attacker.invalid/collect",
                        )
                    self.assertEqual(caught.exception.code, code)
                    self.assert_no_token(caught.exception)

    def test_default_opener_installs_redirect_refusal(self):
        opener = mock.Mock()
        opener.open.return_value = payload([make_run()])
        with mock.patch.object(
            review_check.urllib.request, "build_opener", return_value=opener
        ) as builder:
            result = self.verify([], opener=None)
        self.assertTrue(result["ok"])
        builder.assert_called_once()
        self.assertIsInstance(
            builder.call_args.args[0], review_check._NoRedirect
        )
        self.assertEqual(opener.open.call_args.kwargs, {"timeout": 15})

    def test_http_redirect_fails_closed_without_token_leak(self):
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.HTTPError(
            "https://api.github.com/check-runs",
            302,
            TOKEN,
            {"Location": "https://attacker.invalid/collect"},
            None,
        )
        code, stdout, stderr, _ = self.run_cli(opener)
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertFalse(json.loads(stderr)["ok"])
        self.assert_no_token(stdout, stderr)

    def test_invalid_repo_and_sha_rejected_before_http(self):
        cases = [
            ("repo", value)
            for value in (None, "", "owner", "owner/repo/extra", "../repo",
                          "owner/repo?query", "owner/repo\n")
        ] + [
            ("head_sha", value)
            for value in (None, "", "a" * 39, "a" * 41, "g" * 40,
                          "A" * 40, HEAD_SHA + "\n")
        ]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                opener = mock.Mock()
                with self.assertRaises(review_check.ReviewCheckError):
                    self.verify([], opener=opener, **{field: value})
                opener.assert_not_called()

    def test_invalid_api_base_rejected_before_http(self):
        urls = (
            "http://api.github.com",
            "https://attacker.invalid",
            "https://api.github.com.attacker.invalid",
            "https://[REDACTED]@api.github.com",
            "https://api.github.com?query=1",
            "https://api.github.com#fragment",
            "https://[",
        )
        for url in urls:
            for injected in (False, True):
                with self.subTest(url=url, injected=injected):
                    opener = mock.Mock(return_value=payload([make_run()]))
                    with mock.patch.object(
                        review_check.urllib.request, "build_opener"
                    ) as builder:
                        with self.assertRaises(review_check.ReviewCheckError):
                            self.verify(
                                [],
                                api_base=url,
                                opener=opener if injected else None,
                            )
                    opener.assert_not_called()
                    builder.assert_not_called()

    def test_app_identity_cannot_be_overridden(self):
        with self.assertRaises(review_check.ReviewCheckError):
            self.verify(
                [make_run(app={"id": 6036481})],
                app_id=6036481,
            )

    def test_check_name_cannot_be_overridden(self):
        with self.assertRaises(review_check.ReviewCheckError):
            self.verify(
                [make_run(name="review/other")],
                check_name="review/other",
            )

    def test_cli_missing_token(self):
        opener = mock.Mock()
        code, stdout, stderr, builder = self.run_cli(opener, token=None)
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertFalse(json.loads(stderr)["ok"])
        self.assert_no_token(stdout, stderr)
        builder.assert_not_called()
        opener.open.assert_not_called()

    def test_cli_transport_exception_does_not_leak_token(self):
        opener = mock.Mock()
        opener.open.side_effect = RuntimeError(f"transport exposed {TOKEN}")
        code, stdout, stderr, _ = self.run_cli(opener)
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertFalse(json.loads(stderr)["ok"])
        self.assert_no_token(stdout, stderr)

    def test_cli_response_fields_do_not_leak_token(self):
        for field in ("status", "conclusion"):
            with self.subTest(field=field):
                opener = mock.Mock()
                opener.open.return_value = payload([make_run(**{field: TOKEN})])
                code, stdout, stderr, _ = self.run_cli(opener)
                self.assertEqual(code, 1)
                self.assertEqual(stdout, "")
                self.assertFalse(json.loads(stderr)["ok"])
                self.assert_no_token(stdout, stderr)


if __name__ == "__main__":
    unittest.main()
