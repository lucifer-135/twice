from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
PUBLISH = ROOT / "scripts" / "publish_site.ps1"

@pytest.fixture(scope="module")
def template(load_template):
    return load_template(ROOT / "site" / "template.yaml")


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

    origin, _ = distribution["DistributionConfig"]["Origins"]
    assert origin["OriginAccessControlId"] == {"GetAtt": f"{access_control}.Id"}
    assert settings["OriginAccessControlConfig"]["SigningBehavior"] == "always"


def test_api_is_left_out_until_it_has_a_name(template):
    """The site is there before the app, and stays when the app is deleted."""
    _, distribution = resource(template, "AWS::CloudFront::Distribution")
    settings = distribution["DistributionConfig"]

    assert template["Parameters"]["ApiDomainName"]["Default"] == ""
    _, api_origin = settings["Origins"]
    [api_behaviour] = settings["CacheBehaviors"]["If"][1]
    for condition, _, otherwise in (api_origin["If"], settings["CacheBehaviors"]["If"]):
        assert condition == "HasApi"
        assert otherwise == {"Ref": "AWS::NoValue"}
    assert api_behaviour["TargetOriginId"] == api_origin["If"][1]["Id"]


def test_api_answers_are_not_kept_by_cloudfront(template):
    _, distribution = resource(template, "AWS::CloudFront::Distribution")
    [behaviour] = distribution["DistributionConfig"]["CacheBehaviors"]["If"][1]

    caching_disabled = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
    assert behaviour["PathPattern"] == "/api/*"
    assert behaviour["CachePolicyId"] == caching_disabled
    assert "POST" in behaviour["AllowedMethods"]


@pytest.fixture
def publish(template, run_with_fake_aws):
    return run_with_fake_aws(PUBLISH, template["Outputs"])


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
