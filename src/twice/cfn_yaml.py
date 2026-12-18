"""Read a CloudFormation or SAM template written in YAML.

Templates use short tags such as `!Ref Queue` and `!GetAtt Queue.Arn`, which a plain
YAML loader rejects. Here each tag becomes a CfnTag, so the rules can follow a
reference without resolving anything that only CloudFormation knows.
"""

from dataclasses import dataclass
from pathlib import Path

import yaml

CFN_TAGS = (
    "Ref",
    "GetAtt",
    "Sub",
    "If",
    "Join",
    "Select",
    "Split",
    "FindInMap",
    "Equals",
    "Not",
    "And",
    "Or",
    "Base64",
    "Cidr",
    "ImportValue",
    "GetAZs",
)


@dataclass(frozen=True)
class CfnTag:
    name: str
    value: object


class CfnLoader(yaml.SafeLoader):
    """A safe loader that also accepts the short CloudFormation tags."""


def _construct(loader: CfnLoader, node: yaml.Node, name: str) -> CfnTag:
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
        if name == "GetAtt":
            # !GetAtt Queue.Arn is the short form of [Queue, Arn].
            value = value.split(".", 1)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    return CfnTag(name, value)


for _tag in CFN_TAGS:
    CfnLoader.add_constructor(
        f"!{_tag}", lambda loader, node, name=_tag: _construct(loader, node, name)
    )


def load_template(path: Path) -> dict:
    return yaml.load(path.read_text(encoding="utf-8"), CfnLoader)
