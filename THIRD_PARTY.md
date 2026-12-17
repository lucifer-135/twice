# Third-party software

Twice installs these packages from PyPI. None of their code is copied into this repository.

| Package | Licence | Used for |
|---|---|---|
| boto3 | Apache-2.0 | AWS calls |
| botocore | Apache-2.0 | AWS calls |
| moto | Apache-2.0 | Local stand-in for AWS in tests |
| pytest | MIT | Test runner |
| PyYAML | MIT | Reading YAML files |
| time-machine | MIT | Virtual clock |
| aws-lambda-powertools | MIT-0 | Development and benchmark only |

`uv.lock` lists the exact versions, including the packages these depend on.
