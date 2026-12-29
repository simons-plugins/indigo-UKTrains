"""
Unit tests for per-cycle image generation failure throttling in
image_generator.py (GitHub issue #28).

Background: a persistently failing device retries image generation every
refresh cycle (default 60s), and each retry previously logged ~3 raw
ERROR lines straight to the Event Log via plain logger.error()/exception()
calls -- spamming the Event Log with a device that simply can't render.
_generate_single_image now routes those through PluginLogger's
log_failure()/clear_failure() so the Event Log gets one ERROR per distinct
failure category (not per raw stderr text, which varies), while the file
log still gets every occurrence.

Same RecordingHandler double-attachment pattern as
test_event_log_forwarding.py: PluginLogger's internal logger has
propagate=False, so caplog's root-attached handler can't see it.
"""

import logging
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

import plugin
from image_generator import _generate_single_image, _generate_departure_image
from mocks.mock_indigo import RecordingHandler


@pytest.fixture
def plugin_logger(tmp_path, event_log):
    # debug=False: keeps _generate_single_image's own logger.debug() chatter
    # (e.g. "Generating classic image: ...") out of file_log, so file_log
    # assertions below only see the failure/recovery records under test.
    plugin_id = f"test-imagegen-{uuid.uuid4().hex}"
    return plugin.PluginLogger(plugin_id, tmp_path, debug=False, event_log_handler=event_log)


@pytest.fixture
def file_log(plugin_logger):
    handler = RecordingHandler()
    plugin_logger.logger.addHandler(handler)
    return handler


@pytest.fixture
def plugin_logger_debug(tmp_path, event_log):
    # debug=True this time -- needed to observe the DEBUG-level "non-fatal
    # stderr on success" record in file_log_debug below.
    plugin_id = f"test-imagegen-debug-{uuid.uuid4().hex}"
    return plugin.PluginLogger(plugin_id, tmp_path, debug=True, event_log_handler=event_log)


@pytest.fixture
def file_log_debug(plugin_logger_debug):
    handler = RecordingHandler()
    plugin_logger_debug.logger.addHandler(handler)
    return handler


@pytest.fixture
def paths(tmp_path):
    """Just needs to exist -- subprocess.run is mocked, so text2png.py is
    never actually invoked."""
    return SimpleNamespace(
        plugin_root=tmp_path,
        image_filename=tmp_path / "board.png",
        text_filename=tmp_path / "board.txt",
        parameters_filename=tmp_path / "params.txt",
    )


def make_device(dev_id=1, name="Test Device"):
    return SimpleNamespace(id=dev_id, name=name)


def _run_result(returncode, stderr=""):
    return Mock(returncode=returncode, stdout="", stderr=stderr)


@pytest.mark.unit
class TestPersistentFailureThrottling:
    def test_persistent_failure_varying_stderr_single_event_log_error(
        self, plugin_logger, event_log, file_log, paths
    ):
        """Same failure category (PIL error) recurring over 5 cycles with
        different stderr text each time (a real traceback rarely repeats
        verbatim) must still collapse to one Event Log ERROR -- the
        'changed?' comparison is keyed on category, not the raw message."""
        device = make_device()

        with patch("image_generator.subprocess.run") as run_mock:
            for cycle in range(5):
                run_mock.return_value = _run_result(2, stderr=f"Traceback (cycle {cycle})...")
                result = _generate_single_image(
                    paths.plugin_root, paths.image_filename, paths.text_filename,
                    paths.parameters_filename, True, "classic", device, plugin_logger,
                )
                assert result is False

        assert len(event_log.records) == 1
        assert event_log.records[0].levelno == logging.ERROR
        # The one Event Log line still carries the failure reason.
        assert "PIL error" in event_log.records[0].getMessage()

        # File log gets all 5 occurrences: first at ERROR, the rest at INFO.
        assert [r.levelno for r in file_log.records] == [
            logging.ERROR, logging.INFO, logging.INFO, logging.INFO, logging.INFO,
        ]
        # ...and each retains its own (varying) stderr detail.
        assert "cycle 0" in file_log.records[0].getMessage()
        assert "cycle 4" in file_log.records[4].getMessage()

    def test_different_failure_category_is_not_suppressed(
        self, plugin_logger, event_log, paths
    ):
        """A PIL error followed by a File I/O error (different exit code /
        category) must reach the Event Log as a new ERROR, even though
        both are 'the same key' (same device+style)."""
        device = make_device()

        with patch("image_generator.subprocess.run") as run_mock:
            run_mock.return_value = _run_result(2, stderr="font missing")
            _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device, plugin_logger,
            )
            # Repeat the SAME category first -- proves suppression is
            # actually active, so the different-category assertion below
            # can't pass just because throttling is broken entirely (#28
            # review: degradation-path coverage).
            _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device, plugin_logger,
            )
            assert len(event_log.records) == 1

            run_mock.return_value = _run_result(1, stderr="disk full")
            _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device, plugin_logger,
            )

        assert len(event_log.records) == 2
        assert [r.levelno for r in event_log.records] == [logging.ERROR, logging.ERROR]
        assert "PIL error" in event_log.records[0].getMessage()
        assert "File I/O error" in event_log.records[1].getMessage()

    def test_success_after_failure_emits_one_per_style_recovery_line(
        self, plugin_logger, event_log, paths
    ):
        """Success after a per-style failure must emit exactly one Event
        Log recovery INFO naming that style (#28 review: previously this
        was a silent clear_failure(), so a user watching only classic fail
        and later recover -- with modern untouched -- never saw it come
        back). It must also re-arm the throttle, so the same failure
        category recurring afterwards counts as new again."""
        device = make_device()

        with patch("image_generator.subprocess.run") as run_mock:
            run_mock.return_value = _run_result(2, stderr="font missing")
            _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device, plugin_logger,
            )
            assert len(event_log.records) == 1

            run_mock.return_value = _run_result(0)
            result = _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device, plugin_logger,
            )
            assert result is True
            # Recovery line naming the style, and only one.
            assert len(event_log.records) == 2
            assert event_log.records[1].levelno == logging.INFO
            assert event_log.records[1].getMessage() == (
                "Classic image generation working again for 'Test Device'"
            )

            run_mock.return_value = _run_result(2, stderr="font missing again")
            _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device, plugin_logger,
            )

        assert len(event_log.records) == 3
        assert [r.levelno for r in event_log.records] == [
            logging.ERROR, logging.INFO, logging.ERROR,
        ]

    def test_recovery_under_indigo_does_not_turn_successes_into_failures(
        self, plugin_logger, event_log, paths, monkeypatch
    ):
        """The user-visible symptom from PR #32: under Indigo (no __file__),
        every successful render after one failure raised inside
        log_recovery(), was caught by the broad except, and was logged as a
        fresh "Unexpected error" ERROR each cycle. Successes must stay
        successes and produce exactly one recovery line."""
        monkeypatch.delattr(plugin, "__file__")
        device = make_device()

        with patch("image_generator.subprocess.run") as run_mock:
            run_mock.return_value = _run_result(2, stderr="Traceback...")
            _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device, plugin_logger,
            )
            run_mock.return_value = _run_result(0)
            results = [
                _generate_single_image(
                    paths.plugin_root, paths.image_filename, paths.text_filename,
                    paths.parameters_filename, True, "classic", device, plugin_logger,
                )
                for _ in range(3)
            ]

        assert results == [True, True, True]
        assert [r.levelno for r in event_log.records] == [logging.ERROR, logging.INFO]

    def test_success_with_no_prior_failure_emits_no_recovery_line(
        self, plugin_logger, event_log, paths
    ):
        """log_recovery() is a no-op unless something was actually
        outstanding for that style's key -- a clean run must stay exactly
        as silent as the old clear_failure() call did."""
        device = make_device()

        with patch("image_generator.subprocess.run") as run_mock:
            run_mock.return_value = _run_result(0)
            result = _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device, plugin_logger,
            )

        assert result is True
        assert event_log.records == []

    def test_two_styles_recover_independently_with_distinct_lines(
        self, plugin_logger, event_log, paths
    ):
        """Classic and modern are tracked under separate per-style keys, so
        each style's recovery gets its own line naming that style -- e.g.
        classic recovering while modern is still down (or was never
        enabled) must not be silent."""
        device = make_device()
        modern_filename = paths.image_filename.parent / "board_mobile.png"

        with patch("image_generator.subprocess.run") as run_mock:
            run_mock.return_value = _run_result(2, stderr="font missing")
            _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device, plugin_logger,
            )
            _generate_single_image(
                paths.plugin_root, modern_filename, paths.text_filename,
                paths.parameters_filename, True, "modern", device, plugin_logger,
            )
            assert len(event_log.records) == 2

            run_mock.return_value = _run_result(0)
            _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device, plugin_logger,
            )

        # Only classic recovered -- one new recovery line, naming classic.
        assert len(event_log.records) == 3
        assert event_log.records[2].levelno == logging.INFO
        assert "Classic image generation working again" in event_log.records[2].getMessage()
        assert "Modern" not in event_log.records[2].getMessage()

    def test_two_devices_do_not_throttle_each_other(self, plugin_logger, event_log, paths):
        device_a = make_device(dev_id=1, name="Device A")
        device_b = make_device(dev_id=2, name="Device B")

        with patch("image_generator.subprocess.run") as run_mock:
            run_mock.return_value = _run_result(2, stderr="font missing")
            _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device_a, plugin_logger,
            )
            _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device_b, plugin_logger,
            )

        assert len(event_log.records) == 2

    def test_timeout_and_missing_interpreter_are_throttled_too(
        self, plugin_logger, event_log, paths
    ):
        import subprocess as subprocess_module

        device = make_device()

        with patch("image_generator.subprocess.run") as run_mock:
            run_mock.side_effect = subprocess_module.TimeoutExpired(cmd="text2png.py", timeout=10)
            for _ in range(3):
                result = _generate_single_image(
                    paths.plugin_root, paths.image_filename, paths.text_filename,
                    paths.parameters_filename, True, "classic", device, plugin_logger,
                )
                assert result is False

        assert len(event_log.records) == 1
        assert "timed out" in event_log.records[0].getMessage()


@pytest.mark.unit
class TestGenericExceptionClassification:
    """The `except Exception` branch (subprocess.run itself raising,
    rather than a non-zero exit code) used to key its throttle category on
    the bare exception type name -- so two different OSError messages
    would collapse into one Event Log ERROR, and never reappear. It now
    uses classify_exception() like the Darwin-fetch path (#28 review)."""

    def test_same_exception_type_different_message_is_not_suppressed(
        self, plugin_logger, event_log, paths
    ):
        device = make_device()

        with patch("image_generator.subprocess.run") as run_mock:
            run_mock.side_effect = OSError("disk full")
            _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device, plugin_logger,
            )
            # Repeat the SAME message first -- proves suppression is
            # actually active, so the different-message assertion below
            # can't pass just because throttling is broken entirely (#28
            # review: degradation-path coverage).
            _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device, plugin_logger,
            )
            assert len(event_log.records) == 1

            run_mock.side_effect = OSError("permission denied")
            _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device, plugin_logger,
            )

        assert len(event_log.records) == 2
        assert [r.levelno for r in event_log.records] == [logging.ERROR, logging.ERROR]

    def test_same_exception_message_with_varying_numbers_is_one_event_log_error(
        self, plugin_logger, event_log, paths
    ):
        device = make_device()

        with patch("image_generator.subprocess.run") as run_mock:
            for wrote, of in [(1024, 4096), (2048, 8192), (3000, 9000)]:
                run_mock.side_effect = OSError(f"disk full: wrote {wrote} of {of} bytes")
                _generate_single_image(
                    paths.plugin_root, paths.image_filename, paths.text_filename,
                    paths.parameters_filename, True, "classic", device, plugin_logger,
                )

        assert len(event_log.records) == 1
        assert event_log.records[0].levelno == logging.ERROR


@pytest.mark.unit
class TestSuccessWithNonFatalStderr:
    """text2png.py can exit 0 (image drawn fine) while still printing a
    non-fatal warning to stderr -- e.g. 'No services parsed' overnight when
    there are no trains. That must never reach the Event Log and must not
    be treated as a failure (issue: PR #28 would otherwise forward it as
    ERROR via the WARNING+ Event Log bridge)."""

    def test_success_with_stderr_is_debug_only_not_event_log(
        self, plugin_logger_debug, event_log, file_log_debug, paths
    ):
        device = make_device()

        with patch("image_generator.subprocess.run") as run_mock:
            run_mock.return_value = _run_result(
                0,
                stderr="Warning: No services parsed from .../BFRKTNdepartureBoard.txt\nFile had 8 lines",
            )
            result = _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "modern", device, plugin_logger_debug,
            )

        assert result is True
        # Nothing at WARNING or above reached the Event Log handler.
        assert all(r.levelno < logging.WARNING for r in event_log.records)
        assert len(event_log.records) == 0
        # The stderr detail still lands in the file log, at DEBUG.
        stderr_records = [r for r in file_log_debug.records if "No services parsed" in r.getMessage()]
        assert len(stderr_records) == 1
        assert stderr_records[0].levelno == logging.DEBUG

    def test_failed_generation_with_stderr_still_one_throttled_error(
        self, plugin_logger, event_log, paths
    ):
        """Non-zero return code keeps the existing throttled ERROR path
        untouched -- it already folds stderr into its single message."""
        device = make_device()

        with patch("image_generator.subprocess.run") as run_mock:
            run_mock.return_value = _run_result(2, stderr="Traceback: font missing")
            result = _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "modern", device, plugin_logger,
            )

        assert result is False
        assert len(event_log.records) == 1
        assert event_log.records[0].levelno == logging.ERROR
        assert "font missing" in event_log.records[0].getMessage()


@pytest.mark.unit
class TestUnexpectedExceptionKeepsTraceback:
    """The `except Exception` branch (subprocess.run itself raising) must
    keep the traceback in the file log via exc_info=True -- the Event Log
    line stays the one-liner message (#28 review)."""

    def test_exc_info_present_on_file_record(self, plugin_logger, event_log, file_log, paths):
        device = make_device()

        with patch("image_generator.subprocess.run") as run_mock:
            run_mock.side_effect = OSError("disk full")
            result = _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device, plugin_logger,
            )

        assert result is False
        assert len(file_log.records) == 1
        assert file_log.records[0].exc_info is not None
        assert len(event_log.records) == 1
        # The Event Log line is still the one-liner -- no traceback text in
        # the message itself.
        assert "Traceback" not in event_log.records[0].getMessage()


@pytest.mark.unit
class TestTimeoutStderrDecoding:
    """subprocess.TimeoutExpired hands back bytes for .stderr even though
    `text=True` only governs a *completed* run's stdout/stderr -- decode
    before folding into the message, or a "b'...'" repr leaks into the
    Event Log (#28 review)."""

    def test_bytes_stderr_is_decoded_not_repr_leaked(self, plugin_logger, event_log, paths):
        import subprocess as subprocess_module

        device = make_device()

        with patch("image_generator.subprocess.run") as run_mock:
            run_mock.side_effect = subprocess_module.TimeoutExpired(
                cmd="text2png.py", timeout=10, output=None, stderr=b"font cache building\n",
            )
            result = _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", device, plugin_logger,
            )

        assert result is False
        assert len(event_log.records) == 1
        message = event_log.records[0].getMessage()
        assert "b'" not in message
        assert "font cache building" in message


@pytest.mark.unit
class TestDisabledStyleClearsThrottleState:
    """A style that gets disabled must drop its throttle state -- so
    re-enabling it and hitting the same failure again reaches the Event
    Log as new, not suppressed as 'unchanged' (#28 review)."""

    def test_classic_fails_disabled_reenabled_same_failure_is_error_again(
        self, plugin_logger, event_log, paths
    ):
        device = make_device()
        device.updateStateOnServer = Mock()

        with patch("image_generator.subprocess.run") as run_mock:
            run_mock.return_value = _run_result(2, stderr="font missing")
            result = _generate_departure_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, device, plugin_logger,
                plugin_prefs={'generateClassicBoard': True, 'generateModernBoard': False},
            )
            assert result is False
            assert len(event_log.records) == 1

            # Disable classic -- image_gen:<id>:classic's throttle state
            # must be dropped, not just skipped over.
            result = _generate_departure_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, device, plugin_logger,
                plugin_prefs={'generateClassicBoard': False, 'generateModernBoard': False},
            )
            # Both styles disabled -- a *different* config-key failure, not
            # a repeat of the classic PIL error.
            assert len(event_log.records) == 2

            # Re-enable classic and hit the exact same failure again.
            result = _generate_departure_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, device, plugin_logger,
                plugin_prefs={'generateClassicBoard': True, 'generateModernBoard': False},
            )

        assert result is False
        assert len(event_log.records) == 3
        assert event_log.records[2].levelno == logging.ERROR
        assert "PIL error" in event_log.records[2].getMessage()


@pytest.mark.unit
class TestNoStylesConfigThrottling:
    """The 'no board styles enabled' config-key failure must clear when
    fixed, so breaking the config again the same way reaches the Event Log
    as a new ERROR, not suppressed as 'unchanged' (#28 review)."""

    def test_config_error_fixed_then_broken_again_is_two_errors(
        self, plugin_logger, event_log, paths
    ):
        device = make_device()
        device.updateStateOnServer = Mock()

        result = _generate_departure_image(
            paths.plugin_root, paths.image_filename, paths.text_filename,
            paths.parameters_filename, True, device, plugin_logger,
            plugin_prefs={'generateClassicBoard': False, 'generateModernBoard': False},
        )
        assert result is False
        assert len(event_log.records) == 1
        assert event_log.records[0].levelno == logging.ERROR
        assert "No board styles enabled" in event_log.records[0].getMessage()

        with patch("image_generator.subprocess.run", return_value=_run_result(0)):
            result = _generate_departure_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, device, plugin_logger,
                plugin_prefs={'generateClassicBoard': True, 'generateModernBoard': False},
            )
        assert result is True
        # Fixing it doesn't itself announce a recovery line -- clear_failure(),
        # not log_recovery(), for the config key.
        assert len(event_log.records) == 1

        result = _generate_departure_image(
            paths.plugin_root, paths.image_filename, paths.text_filename,
            paths.parameters_filename, True, device, plugin_logger,
            plugin_prefs={'generateClassicBoard': False, 'generateModernBoard': False},
        )

        assert result is False
        assert len(event_log.records) == 2
        assert event_log.records[1].levelno == logging.ERROR


@pytest.mark.unit
def test_broken_event_log_does_not_turn_recovery_into_render_failure(
    plugin_logger, event_log, file_log, paths, mock_device
):
    key = f"image_gen:{mock_device.id}:classic"
    plugin_logger.log_failure(key, "Previous render failed")

    with patch.object(event_log, "handle", side_effect=RuntimeError("Event Log unavailable")) as emit, \
         patch("image_generator.subprocess.run", return_value=_run_result(0)):
        assert _generate_departure_image(
            paths.plugin_root, paths.image_filename, paths.text_filename,
            paths.parameters_filename, True, mock_device, plugin_logger,
        )
        assert mock_device.states["imageGenerationStatus"] == "success"
        plugin_logger.log_recovery(key, "Already recovered")
        emit.assert_called_once()

    assert any(record.exc_info and key in record.getMessage() for record in file_log.records)


@pytest.mark.unit
def test_success_bookkeeping_error_is_not_a_subprocess_failure(plugin_logger, paths):
    with patch("image_generator.subprocess.run", return_value=_run_result(0)), \
         patch.object(plugin_logger, "log_recovery", side_effect=RuntimeError("bookkeeping")):
        with pytest.raises(RuntimeError, match="bookkeeping"):
            _generate_single_image(
                paths.plugin_root, paths.image_filename, paths.text_filename,
                paths.parameters_filename, True, "classic", make_device(), plugin_logger,
            )
