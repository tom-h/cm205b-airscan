import contextlib
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cm205b_airscan import deployment_runtime
from cm205b_airscan.helper import run_helper

# These are fixed command expectations, independent of helper setup tables.
_COMMANDS = {
    "rgb300": ("helper", "scan.jpg", 26_357_760, (2480, 3508), "RGB", 300),
    "preview": ("preview_helper", "preview.jpg", 27_033_600, (620, 877), "RGB", 75),
    "gray300": ("greyscale_helper", "scan-gray.jpg", 8_785_920, (2480, 3508), "L", 300),
    "rgb600": ("rgb600_helper", "scan-600.jpg", 105_431_040, (4960, 7016), "RGB", 600),
}


def _exercise_command(kind, configured, failure=None):
    """Child process: real helper pipeline; substitute only host/USB/OS resources."""
    from PIL import Image
    from test_device_coordinator import FakeHost

    module_name, artifact, raster_bytes, size, image_mode, dpi = _COMMANDS[kind]
    hosts, transports = [], []

    class Host(FakeHost):
        def __init__(self, **options):
            super().__init__([])
            queues = options.get("allowed_queues", ("CM205b", "CM205b-Greyscale"))
            self.queue_states = dict(zip(queues, (True, False)))
            self.original = dict(self.queue_states)
            hosts.append(self)

        def bind_usb_printer(self, interface):
            if failure == "restoration":
                raise OSError("PRIVATE_HOST_DETAIL")
            super().bind_usb_printer(interface)

    class Transport:
        def __init__(self, *, read_ahead=True):
            # Synchronous RGB600 is an externally important device policy.
            assert read_ahead is (kind != "rgb600")
            self.responses = self._responses()
            self.pending = b""
            self.closed = False
            transports.append(self)

        def _responses(self):
            status = b"S" + b"\0" * 7
            yield status
            yield status
            remaining = raster_bytes
            while remaining:
                length = min(65536, remaining)
                yield b"D" + length.to_bytes(4, "little") + b"\0" * 3
                yield b"\x80" * length
                remaining -= length
            yield status
            yield status

        def open(self):
            pass

        def write(self, payload, *, stream_response=False):
            if len(payload) == 164:
                expected = {
                    "rgb300": (4, 24, 300, 300, 0, 0, 2496, 3520),
                    "preview": (4, 24, 300, 300, 0, 0, 2560, 3520),
                    "gray300": (2, 8, 300, 300, 0, 0, 2496, 3520),
                    "rgb600": (4, 24, 600, 600, 0, 0, 4992, 7040),
                }[kind]
                actual = tuple(
                    int.from_bytes(payload[offset : offset + 4], "little")
                    for offset in (76, 80, 92, 96, 100, 104, 108, 112)
                )
                assert actual == expected, (actual, expected)
            else:
                assert payload in (b"L\0\0\0", b"U\0\0\0")

        def read(self, length):
            if not self.pending:
                self.pending = next(self.responses)
            value, self.pending = self.pending[:length], self.pending[length:]
            return value

        def close(self):
            self.closed = True

        def stop_read_stream(self) -> None:
            pass

    with tempfile.TemporaryDirectory() as temporary, contextlib.ExitStack() as stack:
        root = Path(temporary).resolve()
        state = root / "runtime"
        state.mkdir()
        if failure == "cancel":
            (state / "cancel.request").touch()
        if failure == "stale":
            (state / artifact).write_bytes(b"existing result")
        from test_deployment_configuration import RuntimeConfigTests

        config_path = root / "config.json"
        config_path.write_text(json.dumps(RuntimeConfigTests().config()))
        config_path.chmod(0o640)
        real_divide, real_lstat, real_stat = Path.__truediv__, Path.lstat, Path.stat

        def mapped(path):
            return state if str(path) == "/run/cm205b-airscan" else path

        # Map fixed Linux runtime paths into a disposable real filesystem.
        stack.enter_context(
            patch.object(Path, "__truediv__", lambda p, v: real_divide(mapped(p), v))
        )
        stack.enter_context(patch.object(Path, "lstat", lambda p: real_lstat(mapped(p))))

        def stat(path, **kwargs):
            info = real_stat(mapped(path), **kwargs)
            if path == config_path:
                values = list(info)
                values[4] = 0
                return os.stat_result(values)
            return info

        stack.enter_context(patch.object(Path, "stat", stat))
        if failure == "account":
            stack.enter_context(patch("pwd.getpwnam", side_effect=KeyError("PRIVATE_HOST_DETAIL")))
        else:
            stack.enter_context(
                patch(
                    "pwd.getpwnam",
                    return_value=SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid()),
                )
            )
        stack.enter_context(patch.object(deployment_runtime, "CONFIG_PATH", config_path))
        for name in (
            "helper",
            "preview_helper",
            "greyscale_helper",
            "rgb600_helper",
            "deployment_runtime",
            "linux",
            "usb",
        ):
            module = importlib.import_module("cm205b_airscan." + name)
            for attribute, adapter in (
                ("LinuxCoordinatedHost", Host),
                ("LibusbScannerTransport", Transport),
            ):
                if hasattr(module, attribute):
                    stack.enter_context(patch.object(module, attribute, adapter))
        output = io.BytesIO()
        stream = io.TextIOWrapper(output, write_through=True)
        stack.enter_context(patch.object(sys, "stdout", stream))
        stack.enter_context(patch.object(sys, "argv", ["fixed-helper-command"]))
        result = (
            deployment_runtime.helper_main(kind)
            if configured
            else importlib.import_module("cm205b_airscan." + module_name).main()
        )
        report = json.loads(output.getvalue())
        if failure:
            assert result == 1, (result, report)
            assert report == {
                "schema": 1,
                "status": "failed",
                "phase": ("preflight" if failure in ("stale", "account") else "acquisition"),
            }, report
            assert list(state.iterdir()) == ([] if failure != "stale" else [state / artifact])
            if failure == "stale":
                assert (state / artifact).read_bytes() == b"existing result"
            assert b"PRIVATE_HOST_DETAIL" not in output.getvalue()
        else:
            assert result == 0, report
            assert report["document"] == artifact, report
            assert report["raster_bytes_received"] == raster_bytes, report
            assert all(
                report[key] is True
                for key in (
                    "acquisition_completed",
                    "cleanup_succeeded",
                    "print_queues_restored",
                    "usb_printer_restored",
                )
            ), report
            with Image.open(state / artifact) as image:
                assert (image.size, image.mode) == (size, image_mode)
                assert image.info["dpi"] == (dpi, dpi)
            assert (state / artifact).stat().st_mode & 0o777 == 0o640
            assert report["document_bytes"] == (state / artifact).stat().st_size
            assert list(state.iterdir()) == [state / artifact]
        for host in hosts:
            assert host.queue_states == host.original
            assert host.printer_bound is (failure != "restoration")
            expected_queues = (
                {"synthetic-colour", "synthetic-gray"}
                if configured
                else {"CM205b", "CM205b-Greyscale"}
            )
            assert set(host.queue_states) == expected_queues
        assert all(transport.closed for transport in transports)
        if failure in ("account", "stale"):
            assert not hosts and not transports
        if failure == "cancel":
            assert not transports
        stream.detach()


class PrivilegedHelperTest(unittest.TestCase):
    def _command(self, kind, configured, failure=None):
        # Resolve process identity before importing helpers, just as a command does.
        script = (
            "import os, sys; os.geteuid = lambda: 0; "
            "sys.path.insert(0, sys.argv[1]); "
            "from test_privileged_helper import _exercise_command; "
            f"_exercise_command({kind!r}, {configured!r}, {failure!r})"
        )
        completed = subprocess.run(
            (sys.executable, "-c", script, str(Path(__file__).resolve().parent)),
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode())
        self.assertEqual(completed.stdout, b"")

    def test_fixed_commands_reject_arguments_without_accessing_the_scanner(self):
        for module, *_ in _COMMANDS.values():
            with self.subTest(module=module):
                completed = subprocess.run(
                    (sys.executable, "-m", "cm205b_airscan." + module, "--output", "elsewhere"),
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                self.assertEqual(completed.returncode, 64)
                self.assertEqual(json.loads(completed.stdout), {"schema": 1, "status": "failed"})
                self.assertEqual(completed.stderr, b"")

    def test_cancellation_markers_are_consumed_without_starting_usb_acquisition(self):
        for kind in _COMMANDS:
            for configured in (False, True):
                with self.subTest(kind=kind, configured=configured):
                    self._command(kind, configured, "cancel")

    def test_stale_results_block_acquisition_and_are_preserved_for_recovery(self):
        for kind in _COMMANDS:
            for configured in (False, True):
                with self.subTest(kind=kind, configured=configured):
                    self._command(kind, configured, "stale")

    def test_no_result_is_published_when_printer_restoration_fails(self):
        for kind in _COMMANDS:
            for configured in (False, True):
                with self.subTest(kind=kind, configured=configured):
                    self._command(kind, configured, "restoration")

    def test_configured_account_must_exist_before_the_scanner_is_touched(self):
        self._command("rgb300", True, "account")

    def test_fixed_commands_publish_the_correct_private_result_with_both_host_configurations(self):
        for kind in _COMMANDS:
            for configured in (False, True):
                with self.subTest(kind=kind, configured=configured):
                    self._command(kind, configured)

    def test_configured_helper_reports_preflight_failure_in_the_client_schema(self) -> None:
        output = io.BytesIO()
        with tempfile.TemporaryDirectory() as temporary:
            with (
                patch.object(deployment_runtime, "CONFIG_PATH", Path(temporary) / "missing.json"),
                patch.object(os, "geteuid", return_value=0),
                patch.object(sys, "argv", ["cm205b-airscan-acquire"]),
                patch.object(sys, "stdout", io.TextIOWrapper(output, write_through=True)),
            ):
                result = deployment_runtime.helper_main("rgb300")
                report = json.loads(output.getvalue())

        self.assertEqual(result, 1)
        self.assertEqual(report, {"schema": 1, "status": "failed", "phase": "preflight"})

    def test_root_helper_consumes_cancellation_marker_and_removes_it(self) -> None:
        cancellation_seen = False

        class CancelledSource:
            def scan(self, *, cancel_requested) -> bytes:
                nonlocal cancellation_seen
                cancellation_seen = cancel_requested()
                raise RuntimeError("canceled before acquisition")

        output = io.BytesIO()
        with tempfile.TemporaryDirectory() as temporary:
            state_directory = Path(temporary)
            (state_directory / "cancel.request").write_bytes(b"")

            result = run_helper(
                argv=(),
                state_directory=state_directory,
                output=output,
                effective_uid=lambda: 0,
                source_factory=lambda: CancelledSource(),
            )

            self.assertEqual(list(state_directory.iterdir()), [])

        self.assertTrue(cancellation_seen)
        self.assertEqual(result, 1)
        self.assertEqual(
            json.loads(output.getvalue()),
            {"schema": 1, "status": "failed", "phase": "acquisition"},
        )

    def test_python_module_invocation_executes_the_root_only_helper(self) -> None:
        completed = subprocess.run(
            (sys.executable, "-m", "cm205b_airscan.helper"),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

        self.assertEqual(completed.returncode, 64)
        self.assertEqual(
            json.loads(completed.stdout),
            {"schema": 1, "status": "failed"},
        )
        self.assertEqual(completed.stderr, b"")

    def test_failed_source_reports_only_a_bounded_phase_and_removes_artifacts(self) -> None:
        private_detail = "PRIVATE_USB_OR_PIXEL_DETAIL_MUST_NOT_ESCAPE"

        class FailedSource:
            def scan(self, *, cancel_requested) -> bytes:
                raise RuntimeError(private_detail)

        output = io.BytesIO()
        with tempfile.TemporaryDirectory() as temporary:
            state_directory = Path(temporary)
            result = run_helper(
                argv=(),
                state_directory=state_directory,
                output=output,
                effective_uid=lambda: 0,
                source_factory=lambda: FailedSource(),
            )
            self.assertEqual(list(state_directory.iterdir()), [])

        report_bytes = output.getvalue()
        report = json.loads(report_bytes)
        self.assertEqual(result, 1)
        self.assertEqual(report, {"schema": 1, "status": "failed", "phase": "acquisition"})
        self.assertNotIn(private_detail.encode("ascii"), report_bytes)

    def test_non_root_or_argument_invocation_fails_before_source_creation(self) -> None:
        source_calls = 0

        def source_factory():
            nonlocal source_calls
            source_calls += 1
            raise AssertionError("invalid invocation reached scanner source")

        for argv, uid in (((), 1000), (("--output", "elsewhere"), 0)):
            with self.subTest(argv=argv, uid=uid), tempfile.TemporaryDirectory() as temporary:
                output = io.BytesIO()
                result = run_helper(
                    argv=argv,
                    state_directory=Path(temporary),
                    output=output,
                    effective_uid=lambda uid=uid: uid,
                    source_factory=source_factory,
                )
                self.assertEqual(result, 64)
                self.assertEqual(json.loads(output.getvalue())["status"], "failed")
                self.assertEqual(list(Path(temporary).iterdir()), [])

        self.assertEqual(source_calls, 0)

    def test_root_only_no_argument_helper_publishes_private_file_and_metadata_only(self) -> None:
        document = b"\xff\xd8private-pixels-never-belong-in-report\xff\xd9"

        class Boundary:
            def probe_identity(self):
                raise AssertionError("helper runner receives an already composed source")

            def acquire_rgb300_a4_jpeg(self):
                raise AssertionError("helper runner receives an already composed source")

        class Source:
            def scan(self, *, cancel_requested) -> bytes:
                return document

        output = io.BytesIO()
        with tempfile.TemporaryDirectory() as temporary:
            state_directory = Path(temporary)

            result = run_helper(
                argv=(),
                state_directory=state_directory,
                output=output,
                effective_uid=lambda: 0,
                owner=lambda: (os.getuid(), os.getgid()),
                source_factory=lambda: Source(),
            )

            artifact = state_directory / "scan.jpg"
            self.assertEqual(artifact.read_bytes(), document)
            self.assertEqual(artifact.stat().st_mode & 0o777, 0o640)

        report_bytes = output.getvalue()
        report = json.loads(report_bytes)
        self.assertEqual(result, 0)
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["document"], "scan.jpg")
        self.assertEqual(report["document_bytes"], len(document))
        self.assertNotIn(document, report_bytes)
        self.assertNotIn(b"pixels", report_bytes)


if __name__ == "__main__":
    unittest.main()
