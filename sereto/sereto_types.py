from datetime import timedelta
from typing import Annotated, Any

from annotated_types import Len
from pydantic import SecretBytes, SecretStr, Strict, StringConstraints
from pydantic.functional_validators import AfterValidator, BeforeValidator

from sereto.enums import Risk, TargetExposure

__all__ = [
    "TypeProjectId",
    "TypePathName",
    "TypeCategories",
    "TypePassword",
    "PASSWORD_MIN_LENGTH",
    "PASSWORD_MAX_LENGTH",
    "TypeNonce12B",
    "TypeSalt16B",
    "TypeRisk",
    "TypeRiskOptional",
    "TypeRiskDueDates",
]

TypeRiskDueDates = dict[TargetExposure, dict[Risk, timedelta]]
"""Remediation allowances by exposure and risk; empty mappings and any timedeltas are permitted."""


TypeProjectId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9._-]{1,20}$", strict=True)]
"""Type for project ID.

The value should meet the following requirements:

- It can only contain letters (`a-zA-Z`), numbers (`0-9`), underscore (`_`), dash (`-`), and dot (`.`).
- It should be between 1 and 20 characters long.
"""


TypePathName = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9._-]{1,100}$", strict=True)]
"""Type for path name.

The value should meet the following requirements:

- It can only contain letters (`a-zA-Z`), numbers (`0-9`), underscore (`_`), dash (`-`), and dot (`.`).
- It should be between 1 and 100 characters long.
"""


TypeCategoryName = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9._-]{1,20}$", strict=True)]
"""Type for category name.

The value should meet the following requirements:

- It can only contain letters (`a-zA-Z`), numbers (`0-9`), underscore (`_`), dash (`-`), and dot (`.`).
- It should be between 1 and 20 characters long.
"""


TypeCategories = list[TypeCategoryName]
"""Type for set of categories.

The values should meet the following requirements:

- It can only contain letters (`a-zA-Z`), numbers (`0-9`), underscore (`_`), dash (`-`), and dot (`.`).
- It should be between 1 and 20 characters long.

Example:
    You can provide values such as `dast`, `sast` (or `DAST`, `SAST`), etc.
"""


PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 100

TypePassword = Annotated[SecretStr, Strict(), Len(PASSWORD_MIN_LENGTH, PASSWORD_MAX_LENGTH)]
"""Type for password.

Using SecretStr prevents the password from being printed in logs or tracebacks.

The value should meet the following requirements:

- It should be between 8 and 100 characters long.
"""


def _zero_bytes(value: SecretBytes) -> SecretBytes:
    if all(byte == 0 for byte in value.get_secret_value()):
        raise ValueError("salt contains only zero bytes")
    return value


TypeNonce12B = Annotated[SecretBytes, Len(12, 12), Strict(), AfterValidator(_zero_bytes)]
"""Type for a 12 byte long nonce.

Using SecretBytes prevents the nonce from being printed in logs or tracebacks.

The value must contain at least one non-zero byte. This check is in place to prevent unintentional errors.
"""


TypeSalt16B = Annotated[SecretBytes, Len(16, 16), Strict(), AfterValidator(_zero_bytes)]
"""Type for a 16 byte long salt.

Using SecretBytes prevents the salt from being printed in logs or tracebacks.

The value must contain at least one non-zero byte. This check is in place to prevent unintentional errors.
"""


def _coerce_risk(value: Any) -> Risk:
    """Convert string to Risk enum."""
    match value:
        case Risk():
            return value
        case str():
            return Risk(value)
        case _:
            raise ValueError("unsupported type for Risk")


TypeRisk = Annotated[Risk, BeforeValidator(_coerce_risk)]
"""Type for Risk enum with automatic coercion from string.

Accepts either a Risk enum value or a string that can be converted to Risk.
"""

TypeRiskOptional = TypeRisk | None
"""Type for optional Risk enum with automatic coercion from string.

Accepts either a Risk enum value, a string that can be converted to Risk, or None.
"""
