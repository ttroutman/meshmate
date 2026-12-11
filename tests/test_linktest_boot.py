"""Boot recovery state transitions using simulated systemd commands and no hardware."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


WRAPPER = Path(__file__).resolve().parents[1] / "deploy/live/boot_commands.sh"
DRIVER = r"""
source "$SCRIPT"
systemctl() {
    unit=${!#}
    case "$unit" in
        openhop-repeater.service) return 0 ;;
        mesh-edge.service) state=$fake_worker; wd=$worker_dir ;;
        mesh-edge-archive.service) state=$fake_archive; wd=$archive_dir ;;
        *) return 1 ;;
    esac
    case "$1:$3" in
        show:ActiveState) echo "$state";;
        show:WorkingDirectory) echo "$wd";;
        is-active:*) [[ "$state" == active ]];;
        *) return 1;;
    esac
}
resume_test() {
    echo resume
    fake_worker=active
    fake_archive=active
    worker_dir=$expected
    archive_dir=$expected
}
restore_arm() {
    if [[ "$ready" == first_wait ]]; then ready=yes; return 75; fi
    echo checked-authorization
    [[ "$ready" == yes ]]
}
sleep() { :; }
recover "$expected" resume_test
"""


class BootRecovery(unittest.TestCase):
    def run_state(self, *, worker="active", archive="active", worker_dir="release", archive_dir="release", ready="yes"):
        return subprocess.run(["bash","-c",DRIVER], env=os.environ | {
            "SCRIPT":str(WRAPPER), "expected":"release", "fake_worker":worker,"fake_archive":archive,
            "worker_dir":worker_dir,"archive_dir":archive_dir,"ready":ready},
            text=True,capture_output=True)

    def test_clean_boot_recovers_then_checks_authorization(self):
        r = self.run_state(worker="inactive",archive="inactive",ready="first_wait")
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertEqual(r.stdout.splitlines(),["resume","checked-authorization"])

    def test_active_release_only_checks_the_existing_worker(self):
        r = self.run_state()
        self.assertEqual((r.returncode,r.stdout.splitlines()),(0,["checked-authorization"]))

    def test_partial_activating_and_unrelated_service_are_left_in_place(self):
        for state in ({"worker":"inactive"},{"archive":"activating"},{"worker_dir":"other"},{"archive_dir":"other"}):
            with self.subTest(state=state):
                r = self.run_state(**state)
                self.assertNotEqual(r.returncode,0)
                self.assertEqual(r.stdout,"")

    def test_nontransient_error_is_not_retried(self):
        r = self.run_state(ready="invalid")
        self.assertNotEqual(r.returncode,0)
        self.assertEqual(r.stdout.splitlines(),["checked-authorization"])

    def test_only_the_selected_feed_can_restore_boot_approval(self):
        # Run the actual IPC logic with a private deterministic control stub.
        code = WRAPPER.read_text().split("<<'PY'\n",1)[1].split("\nPY\n",1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)/"mesh_edge"
            d.mkdir()
            (d/"__init__.py").touch()
            (d/"pilot.py").write_text("""
import json,os
def control(sock,op):
    if op=='pilot_status': return json.loads(os.environ['TEST_STATE'])
    assert op=='restore_boot_arm'
    print('restore requested')
    return {'armed':False}
""")
            import json, sys
            live = dict(mode="PILOT",connected=True,linktest_live_negotiated=True,linktest_channel_negotiated=True)
            dm = live | {"linktest_stage": "dm", "linktest_channel_negotiated": False}
            for state, rc, request in (
                (live, 0, True),  # Earlier public-only worker.
                (live | {"linktest_stage": "#bot"}, 0, True),
                (dm, 0, True),
                (dm | {"linktest_stage": "#bot"}, 75, False),
                (live | {"linktest_stage": "dm"}, 75, False),
                (dm | {"linktest_live_negotiated": False}, 75, False),
                (dm | {"connected": False}, 75, False),
                (dm | {"stream_error": "disconnected"}, 75, False),
                ({"mode": "OFF"}, 0, False),
            ):
                out = subprocess.run([sys.executable,"-B","-c",code],cwd=tmp,
                                     env=os.environ|{"TEST_STATE":json.dumps(state)},text=True,capture_output=True)
                self.assertEqual(out.returncode,rc,out.stderr)
                self.assertEqual("restore requested" in out.stdout,request)
