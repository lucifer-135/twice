"""Publishes the page of the blanket app and both reports to the stack twice-pages.

    uv run python scripts/publish_amplify.py

Each upload replaces the whole site, so all three folders have to be there:
app/web, twice-report and twice-app-report.
"""

import io
import time
import urllib.request
import zipfile
from pathlib import Path

import boto3

ROOT = Path(__file__).parent.parent
REGION = "ap-southeast-2"
STACK = "twice-pages"
BRANCH = "main"
# Place on the site: folder with the files.
FOLDERS = {
    "": ROOT / "app" / "web",
    "report/": ROOT / "twice-report",
    "app-report/": ROOT / "twice-app-report",
}


def pack(folders):
    """Return a zip file with the files of every folder at its place on the site."""
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        for prefix, folder in folders.items():
            if not (folder / "index.html").is_file():
                raise SystemExit(f"{folder} has no index.html, so nothing is published")
            for file in sorted(folder.rglob("*")):
                if file.is_file():
                    archive.write(file, prefix + file.relative_to(folder).as_posix())
    return packed.getvalue()


def upload(url, content):
    request = urllib.request.Request(url, data=content, method="PUT")
    # Without this, urllib sends the content type of a form.
    request.add_header("Content-Type", "application/zip")
    urllib.request.urlopen(request, timeout=120).close()


def publish(amplify, app_id, content, upload=upload, sleep=time.sleep):
    branch = {"appId": app_id, "branchName": BRANCH}
    deployment = amplify.create_deployment(**branch)
    upload(deployment["zipUploadUrl"], content)

    job = {**branch, "jobId": deployment["jobId"]}
    status = amplify.start_deployment(**job)["jobSummary"]["status"]
    while status not in ("SUCCEED", "FAILED", "CANCELLED"):
        sleep(2)
        status = amplify.get_job(**job)["job"]["summary"]["status"]
    if status != "SUCCEED":
        raise SystemExit(f"the deployment ended with {status}")


def main():
    content = pack(FOLDERS)
    stacks = boto3.client("cloudformation", region_name=REGION)
    [stack] = stacks.describe_stacks(StackName=STACK)["Stacks"]
    outputs = {item["OutputKey"]: item["OutputValue"] for item in stack["Outputs"]}

    publish(boto3.client("amplify", region_name=REGION), outputs["AppId"], content)
    for prefix in FOLDERS:
        print(f"{outputs['SiteUrl']}/{prefix}index.html")


if __name__ == "__main__":
    main()
