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

The report page comes with these fonts, cut down to their Latin characters. Their licence is in `src/twice/report/static/FONTS.txt`, and each report contains a copy. The page of the blanket app in `app/web/` uses the first two, with the licence in `app/web/FONTS.txt`.

| Font | Licence | Used for |
|---|---|---|
| Anek Latin (Ek Type) | OFL-1.1 | Text and headings |
| Kalam (Indian Type Foundry) | OFL-1.1 | Handwriting on the slips |
| Spline Sans Mono (Sorkin Type) | OFL-1.1 | Code |

`uv.lock` lists the exact versions, including the packages these depend on.
