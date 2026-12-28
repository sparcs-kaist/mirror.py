"""Error-retry test: error-test package fails, retries after errorcontinuetime elapses."""

import time

import pytest


@pytest.mark.integration
def test_error_package_retries_after_errorcontinuetime(mirror_stack):
    """error-test reaches ERROR status and retries after errorcontinuetime (10s).

    error-test points at a nonexistent rsync module. The daemon schedules retries
    once errorcontinuetime has elapsed. Verify errorcount increments.
    """
    # Wait for error-test to fail at least once.
    mirror_stack.wait_for_status("error-test", "ERROR", timeout=30)

    assert mirror_stack.package_status("error-test") == "ERROR", (
        "error-test did not reach ERROR status within 30s"
    )

    package_before = mirror_stack.runtime_package("error-test")
    status_before = package_before["status"]
    error_count_before = status_before["statusinfo"]["errorcount"]
    assert error_count_before >= 1

    # Synchronize the assertion window to a newly observed failure. The fixture
    # may have entered ERROR long before this test starts.
    deadline = time.time() + 15
    while time.time() < deadline:
        package = mirror_stack.runtime_package("error-test")
        info = package["status"]["statusinfo"]
        if info["errorcount"] > error_count_before:
            baseline_count = info["errorcount"]
            baseline_error_time = info["lasterrortime"]
            break
        time.sleep(0.2)
    else:
        raise TimeoutError("error-test did not produce the baseline retry failure")

    retry_deadline = baseline_error_time + 15
    while time.time() < retry_deadline:
        package = mirror_stack.runtime_package("error-test")
        info = package["status"]["statusinfo"]
        if info["errorcount"] > baseline_count:
            retry_gap = info["lasterrortime"] - baseline_error_time
            assert retry_gap >= 10.0, (
                "error-test retry cadence was shorter than errorcontinuetime; "
                f"observed gap={retry_gap:.3f}s"
            )
            return
        time.sleep(0.2)

    raise TimeoutError("error-test did not retry after errorcontinuetime elapsed")
