# Final integration verification follow-ups

- Re-shard `tests/test_config_step_up_phase_1c.py`, `tests/test_step_up_phase_1b.py`, and `tests/test_unauthorized_login.py` by individual test cases. Whole-file runs were stopped at the 450 MiB guard; one earlier single-file observation reached approximately 1.09 GiB RSS.
- Refresh legacy Dashboard integration fixtures that issue protected requests without valid CSRF tokens. Observed failures include lifecycle, DND, dynamic step-up locks, temporary legal drafts, tunnel/WARP, and related audit tests. Keep the centralized CSRF middleware unchanged.
- Reconcile the independent `test_p0_blocker_regressions.py::test_chunked_request_body_is_stopped_at_limit` expectation: its synthetic unauthenticated logout request is rejected with 403 by CSRF before the body stream is consumed, rather than 413.
- Review stale deployment assertions in the legacy audit, Cloudflare, WARP, and tunnel-storage tests against the current Dockerfile and entrypoint; no deployment files were changed during this weather/time/dashboard integration pass.
- Keep external-provider behavior explicitly unverified until official Open-Meteo, Discord, timezone-data, and Google SDK references can be checked; no network calls or dependency installs were performed in this pass.
