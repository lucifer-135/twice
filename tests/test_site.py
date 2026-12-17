import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parent.parent
PUBLISH = ROOT / "scripts" / "publish_site.ps1"

FAKE_AWS = """
import json, os, sys
from pathlib import Path

folder = Path(__file__).parent
with (folder / "calls.jsonl").open("a") as calls:
    calls.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1] == os.environ["FAKE_AWS_FAILS_AT"]:
    sys.exit("denied")
if sys.argv[1] == "cloudformation":
    print((folder / "outputs.json").read_text())
"""


class TemplateLoader(yaml.SafeLoader):
    """Read `!Sub text` as {"Sub": "text"}, because yaml does not know the tags."""


def read_tag(loader, name, node):
    if isinstance(node, yaml.ScalarNode):
        return {name: loader.construct_scalar(node)}
    return {name: loader.construct_sequence(node, deep=True)}


TemplateLoader.add_multi_constructor("!", read_tag)


@pytest.fixture(scope="module")
def template():
    text = (ROOT / "site" / "template.yaml").read_text(encoding="utf-8")
    return yaml.load(text, TemplateLoader)


def resource(template, resource_type):
    """Return the name and properties of the only resource of this type."""
    [(name, found)] = [
        (name, item)
        for name, item in template["Resources"].items()
        if item["Type"] == resource_type
    ]
    return name, found["Properties"]


def test_site_bucket_blocks_public_access(template):
    _, bucket = resource(template, "AWS::S3::Bucket")

    assert bucket["PublicAccessBlockConfiguration"] == {
        "BlockPublicAcls": True,
        "BlockPublicPolicy": True,
        "IgnorePublicAcls": True,
        "RestrictPublicBuckets": True,
    }


def test_only_this_distribution_reads_the_bucket(template):
    distribution, _ = resource(template, "AWS::CloudFront::Distribution")
    _, policy = resource(template, "AWS::S3::BucketPolicy")

    [statement] = policy["PolicyDocument"]["Statement"]
    arn = f"arn:aws:cloudfront::${{AWS::AccountId}}:distribution/${{{distribution}}}"
    assert statement["Action"] == "s3:GetObject"
    assert statement["Principal"] == {"Service": "cloudfront.amazonaws.com"}
    assert statement["Condition"] == {"StringEquals": {"AWS:SourceArn": {"Sub": arn}}}


def test_distribution_signs_its_requests_to_the_bucket(template):
    access_control, settings = resource(
        template, "AWS::CloudFront::OriginAccessControl"
    )
    _, distribution = resource(template, "AWS::CloudFront::Distribution")

    [origin] = distribution["DistributionConfig"]["Origins"]
    assert origin["OriginAccessControlId"] == {"GetAtt": f"{access_control}.Id"}
    assert settings["OriginAccessControlConfig"]["SigningBehavior"] == "always"


@pytest.fixture
def publish(template, tmp_path, monkeypatch):
    """Run the script with a stand-in for `aws` and return its calls."""
    if shutil.which("powershell") is None:
        pytest.skip("publish_site.ps1 needs Windows PowerShell")
    fake = tmp_path / "fake-aws"
    fake.mkdir()
    (fake / "fake_aws.py").write_text(FAKE_AWS)
    (fake / "aws.cmd").write_text(f'@"{sys.executable}" "{fake / "fake_aws.py"}" %*\n')
    # The names come from the template, so a renamed output fails these tests.
    outputs = [
        {"OutputKey": name, "OutputValue": f"the-{name}"}
        for name in template["Outputs"]
    ]
    (fake / "outputs.json").write_text(json.dumps(outputs))
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")

    def run(*arguments, fails_at="nothing"):
        monkeypatch.setenv("FAKE_AWS_FAILS_AT", fails_at)
        command = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass"]
        result = subprocess.run(
            [*command, "-File", str(PUBLISH), *map(str, arguments)],
            capture_output=True,
            text=True,
        )
        log = fake / "calls.jsonl"
        lines = log.read_text().splitlines() if log.exists() else []
        return result, [json.loads(line) for line in lines]

    return run


@pytest.fixture
def page(tmp_path):
    folder = tmp_path / "a page"
    folder.mkdir()
    (folder / "index.html").write_text("<p>Twice</p>")
    return folder


def test_publish_to_the_root_deletes_nothing(publish, page):
    """A delete at the root would remove report/ and app-report/."""
    result, [_, sync, invalidation] = publish("-Dir", page)

    assert sync[:4] == ["s3", "sync", str(page), "s3://the-BucketName/"]
    assert "--delete" not in sync
    assert invalidation[:2] == ["cloudfront", "create-invalidation"]
    assert invalidation[invalidation.index("--distribution-id") + 1] == (
        "the-DistributionId"
    )
    assert invalidation[invalidation.index("--paths") + 1] == "/*"
    assert "the-SiteUrl/index.html" in result.stdout
    assert result.returncode == 0


@pytest.mark.parametrize("prefix", ["report", "/report/"])
def test_publish_under_a_prefix_deletes_old_files_there(publish, page, prefix):
    result, [_, sync, _] = publish("-Dir", page, "-Prefix", prefix)

    assert sync[3] == "s3://the-BucketName/report/"
    assert "--delete" in sync
    assert "the-SiteUrl/report/index.html" in result.stdout


def test_prefix_of_only_a_slash_is_the_root(publish, page):
    _, [_, sync, _] = publish("-Dir", page, "-Prefix", "/")

    assert sync[3] == "s3://the-BucketName/"
    assert "--delete" not in sync


def test_folder_without_a_page_is_not_published(publish, tmp_path):
    """An empty folder would delete the report that is online."""
    result, calls = publish("-Dir", tmp_path, "-Prefix", "report")

    assert calls == []
    assert "index.html" in result.stderr
    assert result.returncode == 1


@pytest.mark.parametrize("service", ["cloudformation", "s3", "cloudfront"])
def test_publish_stops_when_aws_fails(publish, page, service):
    result, calls = publish("-Dir", page, fails_at=service)

    assert calls[-1][0] == service
    assert "the-SiteUrl" not in result.stdout
    assert result.returncode == 1
