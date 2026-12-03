"""Fail-closed verification of the cross-family review Check Run."""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

REVIEW_APP_ID = 6029924
REVIEW_CHECK_NAME = "review/cross-family"

_ALLOWED_API_HOSTS = frozenset({"api.github.com"})
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_HEAD_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SAFE_FIELD_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_MAX_PAGES = 10
_PER_PAGE = 100


class ReviewCheckError(ValueError):
    """Raised when the review check cannot be verified as green."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect so credentials can never leak to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = getattr(req, "full_url", None) or getattr(req, "url", "")
        raise urllib.error.HTTPError(url, code, "redirect refused", headers, fp)


def _sanitize_field(value, token=None):
    if not isinstance(value, str):
        return "invalid"
    if token and token in value:
        return "invalid"
    if not _SAFE_FIELD_RE.fullmatch(value):
        return "invalid"
    return value


def _scrub_token(text, token):
    if token and isinstance(text, str) and token in text:
        return text.replace(token, "invalid")
    return text


def _validate_api_base(api_base, opener=None):
    # Host validation is unconditional: it applies even when an opener
    # is injected, and it always runs before any HTTP call.
    if not isinstance(api_base, str) or not api_base:
        raise ReviewCheckError("review_check_invalid_api_base")
    if api_base.strip() != api_base or any(ord(ch) <= 0x20 for ch in api_base):
        raise ReviewCheckError("review_check_invalid_api_base")
    try:
        parsed = urllib.parse.urlsplit(api_base)
        scheme = parsed.scheme
        hostname = parsed.hostname
        username = parsed.username
        password = parsed.password
        query = parsed.query
        fragment = parsed.fragment
        # Accessing .port can raise ValueError for malformed ports.
        _port = parsed.port
    except ValueError:
        raise ReviewCheckError("review_check_invalid_api_base") from None
    if scheme != "https":
        raise ReviewCheckError("review_check_invalid_api_base")
    if hostname != "api.github.com" or hostname not in _ALLOWED_API_HOSTS:
        raise ReviewCheckError("review_check_invalid_api_base")
    if username or password or query or fragment:
        raise ReviewCheckError("review_check_invalid_api_base")
    return api_base.rstrip("/")


def _call_open_method(open_method, request):
    # Call .open(req, timeout=...) when the callable accepts a timeout,
    # otherwise fall back to .open(req).
    try:
        import inspect

        sig = inspect.signature(open_method)
        params = sig.parameters
        accepts_timeout = "timeout" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (ValueError, TypeError):
        accepts_timeout = True
    if accepts_timeout:
        try:
            return open_method(request, timeout=15)
        except TypeError:
            return open_method(request)
    return open_method(request)


def _open_request(opener, request):
    if opener is None:
        default_opener = urllib.request.build_opener(_NoRedirect())
        return default_opener.open(request, timeout=15)
    # A plain callable opener(req) takes priority. This also handles
    # callable test doubles whose .open attribute is not the transport.
    if callable(opener):
        return opener(request)
    open_method = getattr(opener, "open", None)
    if callable(open_method):
        return _call_open_method(open_method, request)
    raise ReviewCheckError("review_check_invalid_opener")


def _checked_status_code(obj):
    status_code = getattr(obj, "status", None)
    if status_code is None and hasattr(obj, "getcode"):
        try:
            status_code = obj.getcode()
        except Exception:
            raise ReviewCheckError("review_check_invalid_response") from None
    if status_code is not None:
        if type(status_code) is not int or status_code != 200:
            display = status_code if type(status_code) is int else "invalid"
            raise ReviewCheckError(f"review_check_request_failed:http={display}")
    return status_code


def _fetch_json(opener, request):
    try:
        opened = _open_request(opener, request)
        if isinstance(opened, (bytes, bytearray)):
            raw = bytes(opened)
        elif isinstance(opened, str):
            raw = opened.encode("utf-8")
        elif hasattr(opened, "__enter__") and hasattr(opened, "__exit__"):
            with opened as response:
                _checked_status_code(response)
                raw = response.read()
        elif hasattr(opened, "read"):
            try:
                _checked_status_code(opened)
                raw = opened.read()
            finally:
                close = getattr(opened, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
        else:
            raise ReviewCheckError("review_check_invalid_response")
    except ReviewCheckError:
        raise
    except urllib.error.HTTPError as exc:
        code = exc.code if type(getattr(exc, "code", None)) is int else "invalid"
        raise ReviewCheckError(f"review_check_request_failed:http={code}") from None
    except Exception:
        raise ReviewCheckError("review_check_request_failed") from None
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if not isinstance(raw, (bytes, bytearray)):
        raise ReviewCheckError("review_check_invalid_response")
    try:
        payload = json.loads(bytes(raw).decode("utf-8"))
    except Exception:
        raise ReviewCheckError("review_check_invalid_response") from None
    if not isinstance(payload, dict):
        raise ReviewCheckError("review_check_invalid_response")
    return payload


def verify_review_check(repo: str, head_sha: str, token: str, *, api_base: str = "https://api.github.com", app_id: int = REVIEW_APP_ID, check_name: str = REVIEW_CHECK_NAME, opener=None) -> dict:
    if not isinstance(repo, str) or not _REPO_RE.fullmatch(repo):
        raise ReviewCheckError("invalid_repo")
    owner, name = repo.split("/", 1)
    if owner in (".", "..") or name in (".", "..") or ".." in owner or ".." in name:
        raise ReviewCheckError("review_check_invalid_repo")
    if not isinstance(head_sha, str) or not _HEAD_SHA_RE.fullmatch(head_sha):
        raise ReviewCheckError("invalid_head_sha")
    if not isinstance(token, str) or not token.strip():
        raise ReviewCheckError("invalid_token")
    # Identity is pinned strictly; callers cannot weaken it.
    if type(app_id) is not int or isinstance(app_id, bool) or app_id != REVIEW_APP_ID:
        raise ReviewCheckError("review_check_identity_override_forbidden")
    if not isinstance(check_name, str) or check_name != REVIEW_CHECK_NAME:
        raise ReviewCheckError("review_check_identity_override_forbidden")
    base = _validate_api_base(api_base, opener)
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "sov-review-check",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    all_runs = []
    total_count = None
    complete = False
    for page in range(1, _MAX_PAGES + 1):
        query = urllib.parse.urlencode({"check_name": REVIEW_CHECK_NAME, "per_page": _PER_PAGE, "page": page})
        url = f"{base}/repos/{repo}/commits/{head_sha}/check-runs?{query}"
        request = urllib.request.Request(url, method="GET", headers=headers)
        payload = _fetch_json(opener, request)
        runs = payload.get("check_runs")
        if not isinstance(runs, list):
            raise ReviewCheckError("review_check_invalid_response")
        total_count_value = payload.get("total_count")
        if type(total_count_value) is not int or total_count_value < 0:
            raise ReviewCheckError("review_check_invalid_response")
        total_count = total_count_value
        all_runs.extend(runs)
        if len(all_runs) >= total_count:
            complete = True
            break
        # Not exhausted yet: keep paging (even if this page was short)
        # until _MAX_PAGES; truncation is handled after the loop.
    if not complete:
        # Never accept partial history.
        raise ReviewCheckError("review_check_pagination_truncated")
    if total_count is not None and len(all_runs) < total_count:
        raise ReviewCheckError("review_check_pagination_truncated")
    matching = []
    for run in all_runs:
        if not isinstance(run, dict):
            continue
        if run.get("name") != REVIEW_CHECK_NAME:
            continue
        if run.get("head_sha") != head_sha:
            continue
        app = run.get("app")
        if not isinstance(app, dict):
            continue
        run_app_id = app.get("id")
        if type(run_app_id) is not int or run_app_id != REVIEW_APP_ID:
            continue
        run_id = run.get("id")
        if type(run_id) is not int or run_id <= 0:
            raise ReviewCheckError("review_check_invalid_run_id")
        matching.append(run)
    if not matching:
        raise ReviewCheckError("review_check_missing")
    latest = max(matching, key=lambda r: int(r["id"]))
    status = latest.get("status")
    conclusion = latest.get("conclusion")
    if status != "completed" or conclusion != "success":
        safe_status = _sanitize_field(status, token)
        safe_conclusion = _sanitize_field(conclusion, token)
        raise ReviewCheckError(f"review_check_not_green:status={safe_status}:conclusion={safe_conclusion}")
    return {"ok": True, "repo": repo, "head_sha": head_sha, "check_run_id": latest["id"], "app_id": REVIEW_APP_ID, "name": REVIEW_CHECK_NAME, "status": "completed", "conclusion": "success"}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="review_check.py")
    parser.add_argument("repo")
    parser.add_argument("head_sha")
    args = parser.parse_args(argv)
    token = os.environ.get("GH_TOKEN", "")
    try:
        result = verify_review_check(args.repo, args.head_sha, token)
    except ReviewCheckError as exc:
        safe_error = _scrub_token(str(exc), token)
        print(json.dumps({"ok": False, "error": safe_error}, sort_keys=True, separators=(",", ":")), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
