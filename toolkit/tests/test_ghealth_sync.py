"""T53: deploy/ghealth-sync pure-transform unit tests — Google Health API v4
dataPoints JSON -> the import-google-health payload. Fixture shapes follow the
doc pages re-verified 2026-07-18/19 (users.dataTypes.dataPoints reference:
sleep.summary.stagesSummary[{type,minutes,count}], minutes-as-strings,
dailyRestingHeartRate.beatsPerMinute, weight.weightGrams, steps.count, ...).
NO network anywhere in this file — the transforms are pure functions, loaded
from the script file (broker-test idiom: deploy scripts have no .py suffix).
"""
import os
import pathlib
import stat
import types

import pytest

SYNC = pathlib.Path(__file__).resolve().parent.parent.parent / "deploy" / "ghealth-sync"


def _load():
    mod = types.ModuleType("ghealth_sync")
    exec(compile(SYNC.read_text(), str(SYNC), "exec"), mod.__dict__)
    return mod


def _ok(stdout='{"ok": true}'):
    return types.SimpleNamespace(returncode=0, stdout=stdout, stderr="")


def sleep_dp(start="2026-07-16T20:30:00Z", end="2026-07-17T04:30:00Z",
             offset="7200s", asleep="450", in_period="480", stages=None):
    return {
        "name": "users/me/dataTypes/sleep/dataPoints/abc",
        "sleep": {
            "interval": {"startTime": start, "startUtcOffset": offset,
                         "endTime": end, "endUtcOffset": offset},
            "summary": {
                "minutesAsleep": asleep, "minutesAwake": "30",
                "minutesToFallAsleep": "8", "minutesAfterWakeUp": "4",
                "minutesInSleepPeriod": in_period,
                "stagesSummary": stages if stages is not None else [
                    {"type": "DEEP", "minutes": "75", "count": 3},
                    {"type": "REM", "minutes": "100", "count": 5},
                    {"type": "LIGHT", "minutes": "275", "count": 18},
                    {"type": "AWAKE", "minutes": "30", "count": 2},
                ],
            },
        },
    }


# ── sleep ───────────────────────────────────────────────────────────────────

def test_sleep_maps_stages_and_times():
    m = _load()
    days, warns = m.transform({"sleep": [sleep_dp()]})
    assert warns == []
    # session lands on its WAKE date (endTime local: 09:47 +02:00 → 07-17)
    assert list(days) == ["2026-07-17"]
    s = days["2026-07-17"]["sleep"]
    assert s["deep_min"] == 75 and s["rem_min"] == 100
    assert s["light_min"] == 275 and s["awake_min"] == 30
    assert s["awakenings"] == 2                       # AWAKE count
    assert s["time_asleep_hours"] == 7.5              # 450/60
    assert s["time_in_bed_hours"] == 8.0              # 480/60
    # local clock times (UTC + 7200s offset)
    assert s["bedtime"] == "22:30" and s["wake_time"] == "06:30"
    # sleep duration also feeds daily_metrics.sleep_hours
    assert days["2026-07-17"]["metrics"]["sleep_hours"] == 7.5


def test_sleep_longest_session_wins_naps_ignored():
    m = _load()
    nap = sleep_dp(start="2026-07-17T12:00:00Z", end="2026-07-17T12:40:00Z",
                   asleep="38", in_period="40", stages=[])
    days, _ = m.transform({"sleep": [nap, sleep_dp()]})
    assert days["2026-07-17"]["sleep"]["time_asleep_hours"] == 7.5


def test_sleep_classic_without_stage_minutes():
    """Classic (non-staged) sleep: ASLEEP/RESTLESS segments carry no
    deep/rem/light split — stage fields stay absent, duration still lands."""
    m = _load()
    dp = sleep_dp(stages=[{"type": "ASLEEP", "minutes": "430", "count": 1},
                          {"type": "RESTLESS", "minutes": "14", "count": 2}])
    days, _ = m.transform({"sleep": [dp]})
    s = days["2026-07-17"]["sleep"]
    assert "deep_min" not in s and "rem_min" not in s
    assert s["time_asleep_hours"] == 7.5
    assert "awakenings" not in s                      # no AWAKE summary


def test_sleep_tolerates_sleepSummary_container_name():
    """The two doc fetches disagreed on the summary key ('summary' vs
    'sleepSummary') — the transform accepts both."""
    m = _load()
    dp = sleep_dp()
    dp["sleep"]["sleepSummary"] = dp["sleep"].pop("summary")
    days, warns = m.transform({"sleep": [dp]})
    assert warns == []
    assert days["2026-07-17"]["sleep"]["deep_min"] == 75


# ── daily summary types ─────────────────────────────────────────────────────

def test_daily_types_map_to_metrics():
    m = _load()
    days, warns = m.transform({
        "daily-resting-heart-rate": [
            {"date": "2026-07-17", "dailyRestingHeartRate": {"beatsPerMinute": 52}}],
        "daily-heart-rate-variability": [
            {"date": {"year": 2026, "month": 7, "day": 17},
             "dailyHeartRateVariability": {"averageHeartRateVariabilityMilliseconds": 38.5}}],
        "daily-oxygen-saturation": [
            {"date": "2026-07-17", "dailyOxygenSaturation": {"averagePercentage": 98.0}}],
        "daily-respiratory-rate": [
            {"date": "2026-07-17", "dailyRespiratoryRate": {"averageBreathsPerMinute": 14.2}}],
    })
    assert warns == []
    mtr = days["2026-07-17"]["metrics"]
    assert mtr["resting_hr"] == 52 and mtr["hrv_ms"] == 38.5
    assert mtr["spo2_pct"] == 98.0 and mtr["respiratory_rate"] == 14.2


def test_daily_date_inside_payload_container_also_works():
    m = _load()
    days, _ = m.transform({"daily-resting-heart-rate": [
        {"dailyRestingHeartRate": {"beatsPerMinute": 52,
                                   "date": "2026-07-17"}}]})
    assert days["2026-07-17"]["metrics"]["resting_hr"] == 52


# ── interval types: summed per local date ───────────────────────────────────

def test_steps_summed_per_local_date():
    m = _load()
    dp = lambda start, n: {"steps": {"count": str(n)},
                           "interval": {"startTime": start, "endTime": start}}
    days, _ = m.transform({"steps": [
        dp("2026-07-17T06:00:00+02:00", 1200),
        dp("2026-07-17T18:30:00+02:00", 6150),
        dp("2026-07-16T23:30:00+02:00", 500),   # previous local day
    ]})
    assert days["2026-07-17"]["metrics"]["steps"] == 7350
    assert days["2026-07-16"]["metrics"]["steps"] == 500


def test_active_energy_summed():
    m = _load()
    days, _ = m.transform({"active-energy-burned": [
        {"activeEnergyBurned": {"caloriesKcal": 260.0},
         "interval": {"startTime": "2026-07-17T08:00:00+02:00"}},
        {"activeEnergyBurned": {"caloriesKcal": 160.0},
         "interval": {"startTime": "2026-07-17T17:00:00+02:00"}},
    ]})
    assert days["2026-07-17"]["metrics"]["active_energy_kcal"] == 420.0


# ── interval types: one source per day, wearables first (issue #26) ────────

def _src_dp(start, n, platform, form=None, maker=None):
    ds = {"recordingMethod": "PASSIVELY_MEASURED", "platform": platform}
    if form:
        ds["device"] = {"formFactor": form, "manufacturer": maker or "Example"}
    return {"steps": {"count": str(n)}, "dataSource": ds,
            "interval": {"startTime": start, "endTime": start}}


def test_steps_prefer_wearable_over_phone_same_day():
    m = _load()
    notes = []
    days, warns = m.transform({"steps": [
        _src_dp("2026-07-17T08:00:00+02:00", 4000, "FITBIT", "WATCH"),
        _src_dp("2026-07-17T17:00:00+02:00", 3000, "FITBIT", "WATCH"),
        _src_dp("2026-07-17T08:05:00+02:00", 9000, "HEALTH_CONNECT", "PHONE"),
    ]}, notes)
    assert warns == []
    assert days["2026-07-17"]["metrics"]["steps"] == 7000   # watch only
    assert notes == ["steps 2026-07-17: used FITBIT/WATCH/Example; "
                     "left out HEALTH_CONNECT/PHONE/Example"]


def test_steps_fall_back_to_other_devices_without_wearable():
    m = _load()
    days, _ = m.transform({"steps": [
        _src_dp("2026-07-17T08:00:00+02:00", 5000, "FITBIT", "WATCH"),
        _src_dp("2026-07-18T09:00:00+02:00", 2500, "HEALTH_CONNECT", "PHONE"),
        _src_dp("2026-07-18T19:00:00+02:00", 1500, "HEALTH_CONNECT", "PHONE"),
    ]})
    assert days["2026-07-17"]["metrics"]["steps"] == 5000
    assert days["2026-07-18"]["metrics"]["steps"] == 4000   # phone, summed


def test_steps_never_summed_across_unlabelled_platforms():
    """The reported shape carries only platform + recordingMethod: two
    platforms on one day are kept apart and the larger total is used."""
    m = _load()
    days, _ = m.transform({"steps": [
        _src_dp("2026-07-17T08:00:00+02:00", 6200, "FITBIT"),
        _src_dp("2026-07-17T08:00:00+02:00", 5900, "HEALTH_CONNECT"),
    ]})
    assert days["2026-07-17"]["metrics"]["steps"] == 6200


def test_active_energy_uses_the_same_source_rule():
    m = _load()
    dp = lambda start, kcal, platform, form: {
        "activeEnergyBurned": {"caloriesKcal": kcal},
        "dataSource": {"platform": platform,
                       "device": {"formFactor": form}},
        "interval": {"startTime": start}}
    days, _ = m.transform({"active-energy-burned": [
        dp("2026-07-17T08:00:00+02:00", 300.0, "HEALTH_CONNECT", "RING"),
        dp("2026-07-17T08:00:00+02:00", 410.0, "FITBIT", "PHONE"),
    ]})
    assert days["2026-07-17"]["metrics"]["active_energy_kcal"] == 300.0


# ── weight ──────────────────────────────────────────────────────────────────

def test_weight_grams_to_kg_latest_per_date():
    m = _load()
    days, _ = m.transform({"weight": [
        {"weight": {"weightGrams": "67400"},
         "interval": {"startTime": "2026-07-17T07:00:00+02:00"}},
        {"weight": {"weightGrams": "67200"},
         "interval": {"startTime": "2026-07-17T21:00:00+02:00"}},
    ]})
    assert days["2026-07-17"]["weight_kg"] == 67.2


def test_weight_v4_sample_time_shape():
    """Issue #26: the live API returns weight.sampleTime, not an interval."""
    m = _load()
    dp = lambda phys, g: {
        "name": "users/me/dataTypes/weight/dataPoints/x",
        "dataSource": {"recordingMethod": "MANUAL", "platform": "HEALTH_CONNECT"},
        "weight": {"sampleTime": {"physicalTime": phys, "utcOffset": "7200s"},
                   "weightGrams": g}}
    days, warns = m.transform({"weight": [
        dp("2026-07-17T05:00:00Z", "67400"),
        dp("2026-07-17T19:00:00Z", "67200"),
        dp("2026-07-16T22:30:00Z", "68000"),   # 00:30 local on the 17th
    ]})
    assert warns == []
    assert days["2026-07-17"]["weight_kg"] == 67.2
    assert "2026-07-16" not in days


# ── resilience ──────────────────────────────────────────────────────────────

def test_unrecognized_shapes_warn_never_raise():
    m = _load()
    days, warns = m.transform({
        "daily-resting-heart-rate": [{"date": "2026-07-17", "unexpected": {}}],
        "steps": [{"steps": {}}],                       # no count, no interval
        "sleep": [{"sleep": {}}],                       # no interval
    })
    assert days == {}
    assert len(warns) == 3


def test_unknown_data_type_warns():
    m = _load()
    days, warns = m.transform({"blood-glucose": [{"bloodGlucose": {}}]})
    assert days == {} and len(warns) == 1


def test_payload_shape_matches_import_contract():
    """End-to-end shape check: transform output must be exactly the
    import-google-health payload day-dict (date-keyed here, listified by
    build_payload)."""
    m = _load()
    days, _ = m.transform({"sleep": [sleep_dp()],
                           "daily-resting-heart-rate": [
                               {"date": "2026-07-17",
                                "dailyRestingHeartRate": {"beatsPerMinute": 52}}]})
    payload = m.build_payload(days)
    assert set(payload) == {"days"}
    (day,) = payload["days"]
    assert day["date"] == "2026-07-17"
    assert set(day) <= {"date", "metrics", "sleep", "weight_kg"}


# ── container mode (HERMES_GHEALTH_MODE=container) ──────────────────────────
# Fork owner decision 2026-10-28 (docs/PRODUCT_AUTHORITY.md "Fork deployment:
# scheduled Google Health collector container"): the same collector, run
# without a root wrapper or a separate "hermes" data-owner account. Systemd
# mode must stay byte-for-byte unchanged (test_collector_provenance.py and the
# fixtures above already pin it without any env override).

def test_invalid_mode_exits(monkeypatch):
    monkeypatch.setenv("HERMES_GHEALTH_MODE", "bogus")
    with pytest.raises(SystemExit, match="HERMES_GHEALTH_MODE"):
        _load()


def test_default_health_cli_path_differs_by_mode(monkeypatch):
    monkeypatch.delenv("HERMES_HEALTH_CLI", raising=False)
    monkeypatch.delenv("HERMES_GHEALTH_MODE", raising=False)
    assert _load().HEALTH == "/opt/hermes/toolkit/health.py"

    monkeypatch.setenv("HERMES_GHEALTH_MODE", "container")
    assert _load().HEALTH == "/app/toolkit/health.py"


def test_container_mode_config_path_honors_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_GHEALTH_MODE", "container")
    cfg_path = str(tmp_path / "creds.json")
    monkeypatch.setenv("HERMES_GHEALTH_CONFIG", cfg_path)
    assert _load().CONFIG == cfg_path


@pytest.mark.parametrize("mode,env_value,expected", [
    ("systemd", None, 2),
    ("container", None, 3),
    ("systemd", "14", 14),
    ("container", "1", 1),
    ("systemd", "0", 1),             # clamps to the floor
    ("container", "99", 14),         # clamps to the ceiling
    ("systemd", "not-a-number", 2),  # falls back to the mode default
])
def test_lookback_days_env_default_and_clamp(monkeypatch, mode, env_value, expected):
    monkeypatch.setenv("HERMES_GHEALTH_MODE", mode)
    if env_value is None:
        monkeypatch.delenv("HERMES_GHEALTH_LOOKBACK_DAYS", raising=False)
    else:
        monkeypatch.setenv("HERMES_GHEALTH_LOOKBACK_DAYS", env_value)
    assert _load().LOOKBACK_DAYS == expected


def test_container_mode_record_run_executes_without_root(monkeypatch):
    monkeypatch.setenv("HERMES_GHEALTH_MODE", "container")
    m = _load()
    monkeypatch.setattr(m.os, "geteuid", lambda: 1000)  # never root in a container
    calls = []
    monkeypatch.setattr(m.subprocess, "run",
                        lambda *a, **kw: calls.append((a, kw)) or _ok(""))
    state = {
        "started_at": "2026-07-23T01:02:03+00:00", "rows_seen": 1,
        "rows_written": 1, "coverage_from": "2026-07-21",
        "coverage_to": "2026-07-22", "warning_codes": set(),
    }
    m._record_run(state, "success")

    assert calls, "container mode must still record the run without root"
    args = calls[0][0][0]
    assert "sudo" not in args
    assert args[0] == "python3" and args[-2:] == ["collector-run-record", "--stdin"]


def test_systemd_mode_record_run_still_requires_root(monkeypatch):
    """Regression: systemd mode keeps its root-only recorder guard unchanged."""
    monkeypatch.delenv("HERMES_GHEALTH_MODE", raising=False)
    m = _load()
    monkeypatch.setattr(m.os, "geteuid", lambda: 1000)
    calls = []
    monkeypatch.setattr(m.subprocess, "run",
                        lambda *a, **kw: calls.append((a, kw)) or _ok(""))
    state = {
        "started_at": "2026-07-23T01:02:03+00:00", "rows_seen": 1,
        "rows_written": 1, "coverage_from": "2026-07-21",
        "coverage_to": "2026-07-22", "warning_codes": set(),
    }
    m._record_run(state, "success")
    assert calls == []


def _patch_fetch_single_weight(m, monkeypatch):
    """Short-circuit the network: every data type fetches empty except a
    single fictional weight sample, enough to drive one non-empty day through
    transform()/build_payload() without any real API call."""
    def fake_fetch(token, dt, start_local, end_local=None):
        if dt == "weight":
            return [{"weight": {"sampleTime": {"physicalTime": "2026-07-17T05:00:00Z"},
                                "weightGrams": "67000"}}]
        return []
    monkeypatch.setattr(m, "load_config",
                        lambda: {"client_id": "x", "client_secret": "y",
                                 "refresh_token": "z"})
    monkeypatch.setattr(m, "access_token", lambda cfg: "fake-token")
    monkeypatch.setattr(m, "fetch_type", fake_fetch)


def test_container_mode_stages_payload_0600_no_sudo_and_cleans_up(monkeypatch):
    monkeypatch.setenv("HERMES_GHEALTH_MODE", "container")
    m = _load()
    monkeypatch.setattr(m.os, "geteuid", lambda: 1000)
    _patch_fetch_single_weight(m, monkeypatch)

    captured_cmds, staged = [], []

    def fake_run(cmd, **kwargs):
        captured_cmds.append(list(cmd))
        if "import-google-health" in cmd:
            path = cmd[-1]
            staged.append((path, stat.S_IMODE(os.stat(path).st_mode)))
            return _ok()
        return _ok("")

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    m.run_collector()

    assert captured_cmds, "expected at least the import-google-health call"
    assert all("sudo" not in cmd for cmd in captured_cmds)
    assert all(cmd[0] == "python3" for cmd in captured_cmds)
    assert len(staged) == 1
    path, mode = staged[0]
    assert mode == 0o600
    assert not os.path.exists(path), "payload must be removed in finally"
    assert not os.path.exists(os.path.dirname(path)), "staging dir must be removed"


def test_systemd_mode_still_uses_sudo_chown_and_0640_unchanged(monkeypatch):
    monkeypatch.delenv("HERMES_GHEALTH_MODE", raising=False)
    m = _load()
    monkeypatch.setattr(m.os, "geteuid", lambda: 0)
    _patch_fetch_single_weight(m, monkeypatch)

    chown_calls = []
    monkeypatch.setattr(m.shutil, "chown",
                        lambda path, group=None: chown_calls.append((path, group)))

    captured_cmds, staged = [], []

    def fake_run(cmd, **kwargs):
        captured_cmds.append(list(cmd))
        if "import-google-health" in cmd:
            path = cmd[-1]
            staged.append((path, stat.S_IMODE(os.stat(path).st_mode)))
            return _ok()
        return _ok("")

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    m.run_collector()

    assert captured_cmds[0][:3] == ["sudo", "-u", "hermes"]
    assert len(staged) == 1 and staged[0][1] == 0o640
    assert len(chown_calls) == 2  # staging dir, then the payload file
    assert all(group == "hermes" for _, group in chown_calls)


# ── exercise, distance and bounded historical windows ─────────────────────

def exercise_dp(start="2026-08-02T01:30:00Z", end="2026-08-02T02:15:31Z",
                kind="BIKING", summary=None):
    return {"dataSource": {"platform": "FITBIT", "recordingMethod": "ACTIVELY_RECORDED",
                           "device": {"formFactor": "WATCH", "displayName": "Versa 4"}},
            "exercise": {"interval": {"startTime": start, "endTime": end,
                                      "startUtcOffset": "-10800s"},
                         "exerciseType": kind,
                         "metricsSummary": summary if summary is not None else {
                             "caloriesKcal": 300.5, "distanceMillimeters": "12345678",
                             "averageHeartRateBeatsPerMinute": "123"}}}


def test_exercise_units_local_date_and_avg_hr_stored():
    m, notes = _load(), []
    dp = exercise_dp()
    d, session, identity = m.exercise_session(dp)
    assert d == "2026-08-01" and session["minutes"] == 46
    assert session["type"] == "BIKING" and session["source"] == "fitbit-versa4"
    assert session["km"] == 12.346 and session["kcal"] == 300.5
    assert session["avg_hr_bpm"] == 123.0
    days, warns = m.transform({"exercise": [dp]}, notes)
    assert warns == []
    # Owner decision 2026-11-29: avg HR is stored on the workout row itself.
    assert days[d]["workouts"][0]["avg_hr_bpm"] == 123.0
    assert not any("bpm (not stored)" in n for n in notes)
    assert m.build_payload(days)["days"][0]["workouts"][0]["minutes"] == 46


def test_exercise_duration_is_physical_not_dst_wall_clock():
    m = _load()
    dp = exercise_dp(start="2026-10-25T00:30:00Z", end="2026-10-25T02:30:00Z")
    dp["exercise"]["interval"].update(startUtcOffset="7200s", endUtcOffset="3600s")
    assert m.exercise_session(dp)[1]["minutes"] == 120


@pytest.mark.parametrize("kind", ["BIKING", "STRENGTH_TRAINING", "WALKING", "WORKOUT"])
def test_exercise_sparse_sessions_do_not_invent_optional_values(kind):
    m = _load()
    session = m.exercise_session(exercise_dp(kind=kind, summary={}))[1]
    assert set(session) == {"type", "source", "minutes"}


@pytest.mark.parametrize("field,value", [
    ("interval", {}), ("interval", []), ("exerciseType", None),
    ("exerciseType", ""), ("exerciseType", "biking"),
])
def test_exercise_unrecognized_required_shapes_warn(field, value):
    m = _load()
    dp = exercise_dp()
    dp["exercise"][field] = value
    days, warns = m.transform({"exercise": [dp]})
    assert days == {} and any(w.startswith("exercise:") for w in warns)


@pytest.mark.parametrize("start,end", [
    ("bad", "2026-08-02T02:00:00Z"),
    ("2026-08-02T01:00:00", "2026-08-02T02:00:00Z"),
    ("2026-08-02T03:00:00Z", "2026-08-02T02:00:00Z"),
    ("2026-08-02T02:00:00Z", "2026-08-02T02:00:00Z"),
    ("2026-08-02T02:00:00Z", "2026-08-04T02:00:00Z"),
])
def test_exercise_bad_duration_skipped(start, end):
    m = _load()
    days, warns = m.transform({"exercise": [exercise_dp(start, end)]})
    assert days == {} and warns


def test_exercise_invalid_optional_metrics_warn_not_zero():
    m = _load()
    days, warns = m.transform({"exercise": [exercise_dp(summary={
        "caloriesKcal": "NaN", "distanceMillimeters": -1,
        "averageHeartRateBeatsPerMinute": "infinity"})]})
    session = days["2026-08-01"]["workouts"][0]
    assert set(session) == {"type", "source", "minutes"} and len(warns) == 3


def test_exercise_exact_replica_dedupe_prefers_wearable_and_is_order_independent():
    m = _load()
    watch, phone = exercise_dp(), exercise_dp()
    phone["dataSource"] = {"platform": "HEALTH_CONNECT", "device": {"formFactor": "PHONE"}}
    phone["exercise"]["metricsSummary"]["caloriesKcal"] = 999
    later = exercise_dp("2026-08-02T02:30:00Z", "2026-08-02T03:15:31Z")
    a, _ = m.transform({"exercise": [phone, watch, watch, later]})
    b, _ = m.transform({"exercise": [later, watch, phone, watch]})
    assert a == b
    sessions = [w for day in a.values() for w in day["workouts"]]
    assert len(sessions) == 2 and all(w["kcal"] == 300.5 for w in sessions)
    assert all(w["source"] == "fitbit-versa4" for w in sessions)


def distance_dp(start, millimeters, platform="FITBIT", form="WATCH"):
    return {"dataSource": {"platform": platform, "device": {"formFactor": form}},
            "distance": {"millimeters": millimeters,
                         "interval": {"startTime": "2026-08-02T02:30:00Z",
                                      "civilStartTime": start}}}


def test_distance_real_api_shape_civil_dict_is_hashable_and_deduped():
    """The live API returns civilStartTime/civilEndTime as nested dicts — the
    dedupe key must stay hashable (found by the 2026-11-29 backfill)."""
    m = _load()
    real = {"dataSource": {"platform": "FITBIT", "device": {"displayName": "Versa 4"}},
            "distance": {"millimeters": "19600",
                         "interval": {"startTime": "2026-11-27T23:38:00Z",
                                      "endTime": "2026-11-27T23:39:00Z",
                                      "civilStartTime": {"date": {"year": 2026, "month": 11, "day": 27},
                                                         "time": {"hours": 20, "minutes": 38}},
                                      "civilEndTime": {"date": {"year": 2026, "month": 11, "day": 27},
                                                       "time": {"hours": 20, "minutes": 39}}}}}
    days, warns = m.transform({"distance": [real, dict(real)]})
    assert warns == []
    assert days["2026-11-27"]["metrics"]["distance_km"] == 0.02



def test_heart_rate_payload_keys_match_importer_contract():
    """The day payload must carry only importer-accepted metric keys."""
    m = _load()
    days, warns = m.transform({"heart-rate": [hr_dp("95"), hr_dp("120"), hr_dp("80")]})
    assert warns == []
    # real assertion — the importer clamps exactly these keys without rejection
    metrics = m.build_payload(days)["days"][0]["metrics"]
    assert set(metrics) == {"hr_avg", "hr_min", "hr_max"}
    pl = m.build_payload(days)
    assert all(set(day) <= {"date", "metrics"} for day in pl["days"])


def test_distance_real_api_shape_civil_dict_is_hashable_and_deduped():
    """The live API returns civilStartTime/civilEndTime as nested dicts — the
    dedupe key must stay hashable (found by the 2026-11-29 backfill)."""
    m = _load()
    real = {"dataSource": {"platform": "FITBIT", "device": {"displayName": "Versa 4"}},
            "distance": {"millimeters": "19600",
                         "interval": {"startTime": "2026-11-27T23:38:00Z",
                                      "endTime": "2026-11-27T23:39:00Z",
                                      "civilStartTime": {"date": {"year": 2026, "month": 11, "day": 27},
                                                         "time": {"hours": 20, "minutes": 38}},
                                      "civilEndTime": {"date": {"year": 2026, "month": 11, "day": 27},
                                                       "time": {"hours": 20, "minutes": 39}}}}}
    days, warns = m.transform({"distance": [real, dict(real)]})
    assert warns == []
    assert days["2026-11-27"]["metrics"]["distance_km"] == 0.02


def hr_dp(bpm="95", physical="2026-11-29T18:14:28Z", offset="-10800s", civil=None):
    return {"dataSource": {"platform": "FITBIT", "recordingMethod": "PASSIVELY_MEASURED",
                           "device": {"displayName": "Versa 4"}},
            "heartRate": {"sampleTime": {"physicalTime": physical, "utcOffset": offset,
                                         "civilTime": civil if civil is not None else
                                         {"date": {"year": 2026, "month": 11, "day": 29},
                                          "time": {"hours": 15, "minutes": 14, "seconds": 28}}},
                          "beatsPerMinute": bpm}}


def test_heart_rate_daily_aggregate_uses_provider_civil_clock():
    m = _load()
    civil = {"date": {"year": 2026, "month": 11, "day": 27},
             "time": {"hours": 20, "minutes": 30}}
    pts = [hr_dp("95", civil=civil), hr_dp("120", civil=civil), hr_dp("80", civil=civil),
           hr_dp("95", civil=civil)]   # replica — deduped, not double-counted
    days, warns = m.transform({"heart-rate": pts})
    assert warns == []
    met = days["2026-11-27"]["metrics"]
    assert met["hr_min"] == 80.0 and met["hr_max"] == 120.0
    assert met["hr_avg"] == round((95 + 120 + 80) / 3, 1)


def test_heart_rate_utc_fallback_prefers_civil_not_instant_date():
    """23:38 UTC = next civil day in Paris (conftest TZ) — the civil dict must
    win so late-evening samples land on the provider's calendar day."""
    m = _load()
    civil = {"date": {"year": 2026, "month": 11, "day": 27},
             "time": {"hours": 20, "minutes": 38}}
    days, warns = m.transform({"heart-rate": [
        hr_dp("95", physical="2026-11-27T23:38:00Z", civil=civil)]})
    assert warns == [] and "2026-11-27" in days


def test_heart_rate_implausible_and_bad_shapes_warn_never_zero():
    m = _load()
    days, warns = m.transform({"heart-rate": [hr_dp("15"), hr_dp("400"),
                                              {"heartRate": "junk"}, {"junk": 1}]})
    assert days == {} and len(warns) == 4



def test_hr_reduce_and_merge_chunks_equal_one_batch():
    """Incremental per-chunk reduction (bounded memory) must equal the
    whole-batch result: count/sum additive, min/max extremal."""
    m = _load()
    civil = {"date": {"year": 2026, "month": 11, "day": 27},
             "time": {"hours": 20, "minutes": 30}}
    a = hr_dp("95", physical="2026-11-27T23:35:00Z", civil=civil)
    b = hr_dp("120", physical="2026-11-27T23:36:00Z", civil=civil)
    c = hr_dp("80", physical="2026-11-27T23:37:00Z", civil=civil)
    one, w1 = m.transform({"heart-rate": [a, b, c]})
    chunked, w2 = m.transform({}, hr_pre=m.merge_hr(
        m.merge_hr({}, m.hr_reduce([a])), m.hr_reduce([b, c])))
    assert w1 == w2 == []
    assert chunked == one
    met = chunked["2026-11-27"]["metrics"]
    assert met["hr_avg"] == round((95 + 120 + 80) / 3, 1)
    assert met["hr_min"] == 80.0 and met["hr_max"] == 120.0


def test_hr_reduce_implausible_values_warn_never_zero():
    m = _load()
    warns = []
    hr = m.hr_reduce([hr_dp("15"), hr_dp("400"), {"junk": 1}], warns)
    assert hr == {} and len(warns) == 3
    hr2 = m.hr_reduce([hr_dp("95")], warns)
    assert next(iter(hr2["2026-11-29"].values()))["total"] == 1


def test_distance_daily_km_one_source_not_workout_sum():
    m, notes = _load(), []
    one = distance_dp("2026-08-01T23:30:00", "1200000")
    days, warns = m.transform({"distance": [one, one,
        distance_dp("2026-08-01T23:31:00", "800000"),
        distance_dp("2026-08-01T23:30:00", "9000000", "HEALTH_CONNECT", "PHONE")],
        "exercise": [exercise_dp()]}, notes)
    assert warns == []
    assert days["2026-08-01"]["metrics"]["distance_km"] == 2
    assert days["2026-08-01"]["workouts"][0]["km"] == 12.346
    assert any(n.startswith("distance ") for n in notes)


@pytest.mark.parametrize("dp", [{"distance": {}}, {"distance": {"millimeters": "nan"}},
                               distance_dp("bad", -100)])
def test_distance_unrecognized_shapes_warn(dp):
    days, warns = _load().transform({"distance": [dp]})
    assert days == {} and any(w.startswith("distance:") for w in warns)


def test_fetch_exercise_civil_distance_utc_filters_and_pagination(monkeypatch):
    m = _load()
    start = m.datetime(2026, 8, 1, tzinfo=m.ZoneInfo("America/Sao_Paulo"))
    end = start + m.timedelta(days=1)
    urls = []
    def fake_get(token, url):
        urls.append(url)
        return {"dataPoints": [{}], **({"nextPageToken": "next"} if len(urls) % 2 else {})}
    monkeypatch.setattr(m, "get_json", fake_get)
    assert len(m.fetch_type("fake", "exercise", start, end)) == 2
    assert len(m.fetch_type("fake", "distance", start, end)) == 2
    filters = [m.urllib.parse.parse_qs(m.urllib.parse.urlparse(url).query) for url in urls]
    assert filters[0]["filter"] == ['exercise.interval.civil_start_time >= "2026-08-01T00:00:00" AND exercise.interval.civil_start_time < "2026-08-02T00:00:00"']
    assert filters[2]["filter"] == ['distance.interval.start_time >= "2026-08-01T03:00:00Z" AND distance.interval.start_time < "2026-08-02T03:00:00Z"']
    assert filters[1]["pageToken"] == ["next"]


def test_pagination_cap_fails_loud_instead_of_returning_partial_totals(monkeypatch):
    m = _load()
    monkeypatch.setattr(m, "MAX_PAGES", 2)
    monkeypatch.setattr(m, "get_json", lambda *args: {"dataPoints": [{}], "nextPageToken": "more"})
    with pytest.raises(RuntimeError, match="truncated totals"):
        m.fetch_type("fake", "distance", m.datetime(2026, 8, 1, tzinfo=m.timezone.utc))


def test_backfill_window_explicit_exclusive_and_at_most_400_days():
    m = _load()
    now = m.datetime(2026, 11, 29, 12, tzinfo=m.ZoneInfo("America/Sao_Paulo"))
    start, end, backfill = m.collection_window(now, "2026-08-01", "2026-11-29")
    assert backfill and start.isoformat() == "2026-08-01T00:00:00-03:00"
    assert end.isoformat() == "2026-11-29T00:00:00-03:00"
    assert m.collection_window(now, "2025-10-25", "2026-11-29")[2]


@pytest.mark.parametrize("start,end", [
    ("2026-08-01", None), (None, "2026-08-02"), ("", "2026-08-02"),
    ("2026-8-1", "2026-08-02"), ("2026-02-30", "2026-08-02"),
    ("2026-08-02", "2026-08-01"), ("2026-08-01", "2026-08-01"),
    ("2025-10-24", "2026-11-29"), ("2026-08-01", "2026-11-30"),
])
def test_invalid_backfill_window_rejected(start, end):
    m = _load()
    with pytest.raises(ValueError):
        m.collection_window(m.datetime(2026, 11, 29, 12, tzinfo=m.timezone.utc), start, end)


def test_backfill_main_chunks_each_type_daily_and_imports_once(monkeypatch):
    monkeypatch.setenv("HERMES_GHEALTH_MODE", "container")
    monkeypatch.setenv("HERMES_GHEALTH_BACKFILL_FROM", "2026-08-01")
    monkeypatch.setenv("HERMES_GHEALTH_BACKFILL_TO", "2026-08-03")
    m = _load()
    _patch_fetch_single_weight(m, monkeypatch)
    calls, imports = [], []
    def fake_fetch(token, dt, start, end):
        calls.append((dt, start, end))
        return [exercise_dp()] if dt == "exercise" else []
    monkeypatch.setattr(m, "fetch_type", fake_fetch)
    monkeypatch.setattr(m.subprocess, "run", lambda cmd, **kw: imports.append(cmd) or _ok('{"workouts": 1}'))
    state = m._run_state()
    m.main(state)
    # daily chunks for every type except heart-rate, which chunks 3-hourly
    # (2 days × 8) to stay inside the pagination cap and the container RAM cap
    expected = (len(m.ALL_TYPES) - 1) * 2 + 16
    assert len(calls) == expected, calls
    assert all(a < b for _, a, b in calls)
    assert state["coverage_from"] == "2026-08-01" and state["coverage_to"] == "2026-08-02"
    assert state["rows_written"] == 1 and len(imports) == 1


@pytest.mark.parametrize("field,value", [("dataSource", [1]), ("dataSource", {"device": [1]}),
                                       ("exercise", [1]), ("exercise", "wrong")])
def test_exercise_nested_shape_drift_warns(field, value):
    m = _load()
    dp = exercise_dp()
    dp[field] = value
    days, warns = m.transform({"exercise": [dp]})
    assert days == {} and warns


@pytest.mark.parametrize("dp", [{"distance": [1]}, {"distance": {"interval": [1]}},
                               {"distance": {}, "dataSource": [1]}])
def test_distance_nested_shape_drift_warns(dp):
    days, warns = _load().transform({"distance": [dp]})
    assert days == {} and warns


def test_backfill_failed_daily_chunk_discards_entire_type(monkeypatch):
    monkeypatch.setenv("HERMES_GHEALTH_MODE", "container")
    monkeypatch.setenv("HERMES_GHEALTH_BACKFILL_FROM", "2026-08-01")
    monkeypatch.setenv("HERMES_GHEALTH_BACKFILL_TO", "2026-08-03")
    m = _load()
    _patch_fetch_single_weight(m, monkeypatch)
    captured = []
    def fake_fetch(token, dt, start, end):
        if dt == "distance":
            if start.day == 2:
                raise RuntimeError("synthetic page failure")
            return [distance_dp("2026-08-01T23:30:00", "1000000")]
        return [exercise_dp()] if dt == "exercise" else []
    def fake_run(cmd, **kw):
        captured.append(m.json.loads(pathlib.Path(cmd[-1]).read_text()))
        return _ok()
    monkeypatch.setattr(m, "fetch_type", fake_fetch)
    monkeypatch.setattr(m.subprocess, "run", fake_run)
    state = m._run_state()
    m.main(state)
    assert state["partial"] and "fetch_failed.distance" in state["warning_codes"]
    assert "metrics" not in captured[0]["days"][0]
    assert captured[0]["days"][0]["workouts"]


def test_invalid_backfill_fails_before_credentials_or_network(monkeypatch):
    monkeypatch.setenv("HERMES_GHEALTH_MODE", "container")
    monkeypatch.setenv("HERMES_GHEALTH_BACKFILL_FROM", "2026-08-01")
    monkeypatch.delenv("HERMES_GHEALTH_BACKFILL_TO", raising=False)
    m = _load()
    def forbidden():
        pytest.fail("must validate bounds before opening credentials")
    monkeypatch.setattr(m, "load_config", forbidden)
    with pytest.raises(ValueError, match="requires both"):
        m.main()
