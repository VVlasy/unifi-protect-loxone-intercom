"""Tests for unifi_protect_loxone_intercom/video-watchdog.sh.

The real script runs under bash with its external tools replaced by stubs on
PATH, so the recovery ladder can be checked deterministically:

  sleep    advances a fake clock (no real waiting) and plays one step of the
           scenario's feed schedule: "fresh" writes the output frame with the
           current fake time as mtime, "stale" writes nothing. After
           MAX_SLEEPS calls it ends the run by killing the watchdog.
  date     prints the fake clock (cooldown arithmetic).
  pkill    records what the watchdog tried to kill, with the fake time.
  curl     go2rtc's frame.jpeg endpoint: succeeds or fails per scenario.
  asterisk "core show channels count" output per scenario, or a failure.
  ffprobe  reports frame dimensions stored in the frame files.

Defaults are the production values (stale 20 s, poll 5 s, grace 25 s,
go2rtc restart after 4 strikes, 300 s cooldown) unless a test overrides one.
"""
import os
import subprocess
import textwrap

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WATCHDOG = os.path.join(REPO, "unifi_protect_loxone_intercom", "video-watchdog.sh")
START = 1_700_000_000

STUBS = {
    "sleep": r"""
        #!/usr/bin/env bash
        S="$WD_STATE"
        n=$(( $(cat "$S/sleeps") + 1 )); echo "$n" > "$S/sleeps"
        clock=$(cat "$S/clock")
        secs=${1%%.*}; clock=$(( clock + ${secs:-0} )); echo "$clock" > "$S/clock"
        # Feed schedule: line n is the state after this sleep; the last line repeats.
        mode=$(sed -n "${n}p" "$S/feed"); [ -n "$mode" ] || mode=$(tail -n1 "$S/feed")
        if [ "$mode" = fresh ]; then
          cat "$S/out_dims" > "$MJPEG_FILE"
          touch -d "@$clock" "$MJPEG_FILE"
        fi
        if [ "$n" -ge "$MAX_SLEEPS" ]; then kill -TERM "$PPID"; fi
        exit 0
    """,
    "date": r"""
        #!/usr/bin/env bash
        cat "$WD_STATE/clock"
    """,
    "pkill": r"""
        #!/usr/bin/env bash
        echo "$(cat "$WD_STATE/clock") $*" >> "$WD_STATE/pkill.log"
        exit 0
    """,
    "curl": r"""
        #!/usr/bin/env bash
        out=""
        while [ $# -gt 0 ]; do
          case "$1" in -o) out="$2"; shift 2 ;; *) shift ;; esac
        done
        echo "$(cat "$WD_STATE/clock")" >> "$WD_STATE/curl.log"
        if [ "$(cat "$WD_STATE/go2rtc")" = frames ]; then
          cat "$WD_STATE/src_dims" > "$out"; exit 0
        fi
        exit 22
    """,
    "asterisk": r"""
        #!/usr/bin/env bash
        [ "$(cat "$WD_STATE/calls")" = down ] && exit 1
        cat "$WD_STATE/calls"
    """,
    "ffprobe": r"""
        #!/usr/bin/env bash
        # last argument is the file; its content is "W,H"
        for f; do :; done
        cat "$f" 2>/dev/null
    """,
}


class Run:
    def __init__(self, kills, log, curl_times):
        self.kills = kills          # list of (fake_time, args)
        self.log = log
        self.curl_times = curl_times

    def times(self, needle):
        return [t - START for t, a in self.kills if needle in a]


def run_watchdog(tmp_path, feed, *, go2rtc="none", calls="0 active calls",
                 out_dims="1280,720", src_dims="1920,1080", max_sleeps=40, env=None):
    state = tmp_path / "state"
    bindir = tmp_path / "bin"
    state.mkdir()
    bindir.mkdir()
    for name, body in STUBS.items():
        p = bindir / name
        p.write_text(textwrap.dedent(body).lstrip())
        p.chmod(0o755)
    (state / "clock").write_text(str(START))
    (state / "sleeps").write_text("0")
    (state / "feed").write_text("\n".join(feed) + "\n")
    (state / "go2rtc").write_text(go2rtc)
    (state / "calls").write_text(calls)
    (state / "out_dims").write_text(out_dims)
    (state / "src_dims").write_text(src_dims)
    (state / "pkill.log").write_text("")
    (state / "curl.log").write_text("")
    frame = tmp_path / "cam.jpg"

    e = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "WD_STATE": str(state),
        "MAX_SLEEPS": str(max_sleeps),
        "MJPEG_FILE": str(frame),
        "WATCHDOG_TMP": str(tmp_path),
        "GO2RTC_API": "http://go2rtc.invalid",
    }
    e.update(env or {})
    p = subprocess.run(["bash", WATCHDOG], env=e, capture_output=True, text=True, timeout=60)
    kills = []
    for line in (state / "pkill.log").read_text().splitlines():
        t, args = line.split(" ", 1)
        kills.append((int(t), args))
    curl_times = [int(x) for x in (state / "curl.log").read_text().split()]
    return Run(kills, p.stdout + p.stderr, curl_times)


def test_healthy_feed_triggers_no_restarts(tmp_path):
    r = run_watchdog(tmp_path, ["fresh"], go2rtc="frames",
                     out_dims="1280,720", src_dims="1920,1080", max_sleeps=60)
    assert r.kills == [], r.log
    # the periodic geometry check did run and found nothing wrong
    assert r.curl_times, r.log


def test_stale_feed_ladder_and_go2rtc_restart(tmp_path):
    """Camera lost and go2rtc has no frames: the 1.0.9 production incident."""
    r = run_watchdog(tmp_path, ["stale"], go2rtc="none", max_sleeps=5)
    # sleep 1 is the 25 s grace; each strike is followed by another 25 s grace.
    assert r.times("-f image2") == [25, 50, 75, 100], r.log
    assert r.times("-x mjpg_streamer") == [50, 100], r.log
    assert r.times("-x go2rtc") == [100], r.log
    # SIGKILL on purpose: a graceful exit could be code 0, which the bridge ignores
    assert any(a == "-KILL -x go2rtc" for _, a in r.kills), r.kills
    assert "restarting go2rtc" in r.log


def test_go2rtc_restart_respects_cooldown(tmp_path):
    r = run_watchdog(tmp_path, ["stale"], go2rtc="none", max_sleeps=17)
    # strike 4 at t=100 restarts; strikes 8 (200 s) and 12 (300 s) are inside the
    # 300 s cooldown measured from t=100; strike 16 (t=400) is past it.
    assert r.times("-x go2rtc") == [100, 400], r.log
    assert r.log.count("cooldown 300s") == 2


def test_go2rtc_kept_when_it_still_serves_frames(tmp_path):
    r = run_watchdog(tmp_path, ["stale"], go2rtc="frames", max_sleeps=10)
    assert r.times("-x go2rtc") == [], r.log
    assert len(r.times("-f image2")) >= 8
    assert "problem is downstream" in r.log


@pytest.mark.parametrize("calls", ["1 active call", "2 active calls"])
def test_go2rtc_not_restarted_during_a_call(tmp_path, calls):
    r = run_watchdog(tmp_path, ["stale"], go2rtc="none", calls=calls, max_sleeps=10)
    assert r.times("-x go2rtc") == [], r.log
    assert "not restarting go2rtc mid-call" in r.log


def test_go2rtc_restarted_when_asterisk_cannot_be_asked(tmp_path):
    # Asterisk down -> there is no call to protect; recovery must not stall on it.
    r = run_watchdog(tmp_path, ["stale"], go2rtc="none", calls="down", max_sleeps=5)
    assert r.times("-x go2rtc") == [100], r.log


def test_go2rtc_restart_can_be_disabled(tmp_path):
    r = run_watchdog(tmp_path, ["stale"], go2rtc="none", max_sleeps=12,
                     env={"VIDEO_GO2RTC_RESTART_STRIKES": "0"})
    assert r.times("-x go2rtc") == [], r.log
    assert r.times("-f image2"), r.log


def test_strikes_reset_after_a_fresh_frame(tmp_path):
    # 3 stale strikes, recovery, then a second outage of 3 strikes: never 4 in a
    # row, so go2rtc is left alone. (A frame left on disk only counts as stale
    # once it is older than 20 s, hence the 7 stale polls in the second outage.)
    feed = ["stale"] * 3 + ["fresh"] * 2 + ["stale"] * 7 + ["fresh"]
    r = run_watchdog(tmp_path, feed, go2rtc="none", max_sleeps=18)
    assert r.log.count("(strike 1)") == 2, r.log
    assert r.log.count("(strike 3)") == 2, r.log
    assert "(strike 4)" not in r.log, r.log
    assert r.times("-x go2rtc") == [], r.log


def test_geometry_mismatch_restarts_transcode(tmp_path):
    # Output still portrait from a boot-time probe, source now landscape.
    r = run_watchdog(tmp_path, ["fresh"], go2rtc="frames",
                     out_dims="720,1280", src_dims="1920,1080", max_sleeps=12)
    assert r.times("-f image2"), r.log
    assert r.times("-x go2rtc") == []
    assert "geometry mismatch" in r.log


def test_geometry_check_skipped_when_rotating_on_purpose(tmp_path):
    r = run_watchdog(tmp_path, ["fresh"], go2rtc="frames",
                     out_dims="720,1280", src_dims="1920,1080", max_sleeps=20,
                     env={"MJPEG_TRANSPOSE": "1"})
    assert r.kills == [], r.log
