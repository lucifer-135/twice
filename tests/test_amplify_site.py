"""The site on Amplify Hosting, for an account that may not use CloudFront yet."""

import importlib.util
import io
import zipfile
from pathlib import Path

import boto3
import pytest
import yaml
from botocore.stub import Stubber

ROOT = Path(__file__).parent.parent
SCRIPT = ROOT / "scripts" / "publish_amplify.py"
UPLOAD_URL = "https://upload.example/site.zip"


@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("publish_amplify", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def app(load_template):
    template = load_template(ROOT / "site" / "amplify.yaml")
    return template["Resources"]["Site"]["Properties"]


def test_calls_to_the_api_reach_the_blanket_app(app):
    [rule] = app["CustomRules"]

    assert rule["Source"] == "/api/<*>"
    assert rule["Target"] == {"Sub": "https://${ApiDomainName}/api/<*>"}
    # 200 passes the request on. A redirect would lose the body of a POST.
    assert rule["Status"] == "200"


def test_pages_carry_the_security_headers(app):
    [entry] = yaml.safe_load(app["CustomHeaders"])["customHeaders"]

    headers = {header["key"]: header["value"] for header in entry["headers"]}
    assert entry["pattern"] == "**"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "SAMEORIGIN"
    assert "Strict-Transport-Security" in headers


@pytest.fixture
def folders(tmp_path):
    """Return one folder per place on the site, as the script takes them."""
    found = {}
    for prefix, name in {"": "web", "report/": "out", "app-report/": "app-out"}.items():
        folder = tmp_path / name
        (folder / "hazards").mkdir(parents=True)
        (folder / "index.html").write_text(name)
        (folder / "hazards" / "TW01.html").write_text(name)
        found[prefix] = folder
    return found


def test_archive_holds_the_page_and_both_reports(script, folders):
    archive = zipfile.ZipFile(io.BytesIO(script.pack(folders)))

    assert archive.read("index.html") == b"web"
    assert archive.read("report/index.html") == b"out"
    # A backslash would make one file with a strange name out of this one.
    assert archive.read("app-report/hazards/TW01.html") == b"app-out"
    assert len(archive.namelist()) == 6


def test_folder_without_a_page_is_not_packed(script, folders):
    """Each upload replaces the whole site, so a missing report would vanish."""
    (folders["report/"] / "index.html").unlink()

    with pytest.raises(SystemExit, match="no index.html"):
        script.pack(folders)


@pytest.fixture
def amplify():
    client = boto3.client("amplify", region_name="ap-southeast-2")
    with Stubber(client) as stub:
        stub.add_response(
            "create_deployment",
            {"jobId": "7", "fileUploadUrls": {}, "zipUploadUrl": UPLOAD_URL},
            {"appId": "the-app", "branchName": "main"},
        )
        yield client, stub


def add_job(stub, status):
    summary = {
        "jobArn": "arn",
        "jobId": "7",
        "commitId": "",
        "commitMessage": "",
        "commitTime": 0,
        "startTime": 0,
        "status": status,
        "jobType": "MANUAL",
    }
    arguments = {"appId": "the-app", "branchName": "main", "jobId": "7"}
    if status == "PENDING":
        stub.add_response("start_deployment", {"jobSummary": summary}, arguments)
    else:
        job = {"job": {"summary": summary, "steps": []}}
        stub.add_response("get_job", job, arguments)


def test_publish_uploads_and_waits_for_the_end(script, amplify):
    client, stub = amplify
    for status in ("PENDING", "RUNNING", "SUCCEED"):
        add_job(stub, status)
    uploads = []

    script.publish(
        client, "the-app", b"zip", lambda *call: uploads.append(call), lambda _: None
    )

    assert uploads == [(UPLOAD_URL, b"zip")]
    stub.assert_no_pending_responses()


def test_failed_deployment_is_not_reported_as_published(script, amplify):
    client, stub = amplify
    for status in ("PENDING", "FAILED"):
        add_job(stub, status)

    with pytest.raises(SystemExit, match="FAILED"):
        script.publish(
            client, "the-app", b"zip", lambda *call: None, lambda _: None
        )
