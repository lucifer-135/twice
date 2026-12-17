import pytest


@pytest.fixture(autouse=True)
def aws_env(monkeypatch):
    """Keep every test away from the developer's real AWS account."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")
    # boto3 fails on a profile that is not configured, even when keys are set.
    monkeypatch.delenv("AWS_PROFILE", raising=False)
