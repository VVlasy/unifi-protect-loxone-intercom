"""End-to-end smoke test of the built add-on image.

Skipped unless SMOKE_IMAGE names an image (CI sets it; locally:
`SMOKE_IMAGE=intercom:test python3 -m pytest tests/test_container_smoke.py`).
Needs Docker with host networking and free ports 1984/1985/5060/5070/8088/
8554/8555 plus 11985/18554/18555 for the fake camera.

A second container from the same image runs go2rtc with an ffmpeg test
pattern (H.264 + AAC over RTSP) in place of the Protect doorbell. The add-on
container starts the way the HA Supervisor starts it (/run.sh with
/data/options.json), with production-like options: SIP relay mode, a non-
default extension and MJPEG basic auth. The tests then check what Loxone
depends on: a live, changing JPEG on :1984, SIP answered through the relay,
and the bridge's ARI app up. The last tests break the video path the two ways
seen in production (go2rtc dying, camera dropping out) and require the image
to recover on its own. Protect itself is not reachable; the bridge only
contacts it when a call starts.
"""
import json
import os
import socket
import subprocess
import time
import urllib.error
import urllib.request
import uuid

import pytest

IMAGE = os.environ.get("SMOKE_IMAGE")
pytestmark = pytest.mark.skipif(not IMAGE, reason="SMOKE_IMAGE not set")

PREFIX = f"smoke-{uuid.uuid4().hex[:6]}"
CAM = f"{PREFIX}-cam"
APP = f"{PREFIX}-app"
EXT = "380099"
AUTH = ("loxone", "s3cret")
SNAPSHOT = "http://127.0.0.1:1984/?action=snapshot"

CAM_YAML = """
streams:
  doorbell:
    - "exec:ffmpeg -hide_banner -loglevel error -re -f lavfi -i testsrc2=size=1280x720:rate=10 -f lavfi -i sine=frequency=800:sample_rate=48000 -c:v libx264 -preset ultrafast -tune zerolatency -g 10 -pix_fmt yuv420p -c:a aac -f rtsp {output}"
api:
  listen: ":11985"
rtsp:
  listen: ":18554"
webrtc:
  listen: ":18555"
"""


def sh(*args, check=True, timeout=120):
    p = subprocess.run(list(args), capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise AssertionError(f"{args} failed ({p.returncode}): {p.stdout}{p.stderr}")
    return p.stdout


def app_exec(cmd, check=True):
    return sh("docker", "exec", APP, "bash", "-c", cmd, check=check)


def wait_for(what, fn, timeout):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            res = fn()
            if res:
                return res
        except Exception as e:  # noqa: BLE001 - keep polling, report the last error
            last = e
        time.sleep(2)
    raise AssertionError(f"timed out after {timeout}s waiting for {what} (last error: {last!r})")


def snapshot(auth=AUTH):
    req = urllib.request.Request(SNAPSHOT)
    if auth:
        import base64
        tok = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
        req.add_header("Authorization", f"Basic {tok}")
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.read()


def is_jpeg(b):
    return len(b) > 1000 and b[:2] == b"\xff\xd8"


def frames_changing():
    a = snapshot()
    time.sleep(1.5)
    b = snapshot()
    return is_jpeg(a) and is_jpeg(b) and a != b


def frames_frozen():
    a = snapshot()
    time.sleep(6)
    return a == snapshot()


@pytest.fixture(scope="module", autouse=True)
def stack(tmp_path_factory):
    d = tmp_path_factory.mktemp("smoke")
    (d / "cam.yaml").write_text(CAM_YAML)
    data = d / "data"
    data.mkdir()
    (data / "options.json").write_text(json.dumps({
        "protect_camera_path": "rtsp://127.0.0.1:18554/doorbell",
        "protect_base": "https://127.0.0.1:9",
        "protect_api_key": "smoke-test",
        "camera_id": "smoke-test",
        "doorbell_extension": EXT,
        "mjpeg_fps": 10,
        "mjpeg_scale_w": 1280,
        "mjpeg_quality": 5,
        "mjpeg_rotation": "none",
        "sip_external_address": "203.0.113.10",   # IP literal: relay mode, no DNS
        "sip_local_net": "127.0.0.0/8,192.168.0.0/16",
        "mjpeg_auth_user": AUTH[0],
        "mjpeg_auth_pass": AUTH[1],
        "debug_sip": False,
    }))
    os.chmod(d, 0o755)
    sh("docker", "run", "-d", "--name", CAM, "--network", "host",
       "-v", f"{d / 'cam.yaml'}:/cam.yaml:ro", "--entrypoint", "/app/go2rtc",
       IMAGE, "-config", "/cam.yaml")
    sh("docker", "run", "-d", "--name", APP, "--network", "host",
       "-v", f"{data}:/data:ro", IMAGE)
    yield
    for name in (APP, CAM):
        print(f"\n===== docker logs {name} (tail) =====")
        print(sh("docker", "logs", "--tail", "150", name, check=False, timeout=30))
    sh("docker", "rm", "-f", APP, CAM, check=False, timeout=60)


def test_mjpeg_serves_live_frames():
    wait_for("changing JPEG frames on :1984", frames_changing, 120)


def test_mjpeg_requires_basic_auth():
    with pytest.raises(urllib.error.HTTPError) as e:
        snapshot(auth=None)
    assert e.value.code == 401


def test_options_rendered_for_relay_mode():
    assert "bind = 127.0.0.1:5070" in app_exec("cat /etc/asterisk/pjsip.conf")
    # relay mode: Asterisk must not get external_* rewriting (guardrail 6)
    assert "external_" not in app_exec("cat /etc/asterisk/pjsip_transport_extra.conf")
    assert f"exten => {EXT},1" in app_exec("cat /etc/asterisk/extensions.conf")
    assert "rtsp://127.0.0.1:18554/doorbell#backchannel=0#media=video" in app_exec("cat /app/go2rtc.yaml")


def test_sip_options_answered_through_relay():
    def ask():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        s.settimeout(3)
        port = s.getsockname()[1]
        call_id = uuid.uuid4().hex
        msg = (f"OPTIONS sip:{EXT}@127.0.0.1 SIP/2.0\r\n"
               f"Via: SIP/2.0/UDP 127.0.0.1:{port};rport;branch=z9hG4bK{call_id[:10]}\r\n"
               f"Max-Forwards: 70\r\n"
               f"From: <sip:smoke@127.0.0.1>;tag={call_id[:8]}\r\n"
               f"To: <sip:{EXT}@127.0.0.1>\r\n"
               f"Call-ID: {call_id}\r\nCSeq: 1 OPTIONS\r\n"
               f"Contact: <sip:smoke@127.0.0.1:{port}>\r\n"
               f"Content-Length: 0\r\n\r\n")
        try:
            s.sendto(msg.encode(), ("127.0.0.1", 5060))
            data, src = s.recvfrom(65535)
        finally:
            s.close()
        assert src[1] == 5060, "reply must come from the relay port"
        return data.decode(errors="replace")

    reply = wait_for("SIP reply on :5060", ask, 60)
    assert reply.startswith("SIP/2.0 200"), reply


def test_bridge_registered_its_ari_app():
    wait_for("ARI app doorbellbridge",
             lambda: "doorbellbridge" in app_exec("asterisk -rx 'ari show apps'", check=False), 90)


def test_go2rtc_serves_the_doorbell_stream():
    out = wait_for("go2rtc streams API",
                   lambda: app_exec("curl -sf http://127.0.0.1:1985/api/streams", check=False), 30)
    assert "unifi_doorbell_video" in out


def test_recovers_after_go2rtc_dies():
    """go2rtc killed -> bridge exits -> supervisord restarts it -> new go2rtc."""
    old = app_exec("pgrep -x go2rtc").split()
    app_exec("pkill -KILL -x go2rtc")
    wait_for("a new go2rtc process",
             lambda: (lambda new: new and new != old)(app_exec("pgrep -x go2rtc", check=False).split()),
             60)
    wait_for("frames flowing again after go2rtc restart", frames_changing, 180)


def test_recovers_after_camera_outage():
    sh("docker", "stop", "-t", "1", CAM)
    wait_for("the image to freeze while the camera is gone", frames_frozen, 90)
    time.sleep(30)
    sh("docker", "start", CAM)
    wait_for("frames flowing again after the camera came back", frames_changing, 240)
