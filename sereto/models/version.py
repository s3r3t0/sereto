from collections.abc import Callable
from functools import total_ordering
from typing import Annotated, Any, Self

from pydantic import (
    ConfigDict,
    GetJsonSchemaHandler,
    RootModel,
    ValidationError,
    field_validator,
    model_serializer,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import core_schema
from semver import Version

from sereto.exceptions import SeretoTypeError, SeretoValueError

__all__ = ["SeretoVersion", "ProjectVersion", "validate_version"]


class _VersionPydanticAnnotation:
    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        _source_type: Any,
        _handler: Callable[[Any], core_schema.CoreSchema],
    ) -> core_schema.CoreSchema:
        def validate_from_str(value: str) -> Version:
            return Version.parse(value)

        from_str_schema = core_schema.chain_schema(
            [
                core_schema.str_schema(),
                core_schema.no_info_plain_validator_function(validate_from_str),
            ]
        )

        return core_schema.json_or_python_schema(
            json_schema=from_str_schema,
            python_schema=core_schema.union_schema(
                [
                    core_schema.is_instance_schema(Version),
                    from_str_schema,
                ]
            ),
            serialization=core_schema.to_string_ser_schema(),
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls, _core_schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        return handler(core_schema.str_schema())


VersionPydanticAnnotation = Annotated[Version, _VersionPydanticAnnotation]


@total_ordering
class SeretoVersion(RootModel[VersionPydanticAnnotation]):
    model_config = ConfigDict(revalidate_instances="always")

    root: VersionPydanticAnnotation

    @field_validator("root", mode="after")
    @classmethod
    def prerelease_build_not_set(cls, v: Version) -> Version:
        if v.prerelease is not None or v.build is not None:
            raise ValueError("only major, minor, patch parts supported")
        return v

    @model_serializer()
    def serialize_model(self) -> str:
        return self.__str__()

    def __str__(self) -> str:
        return self.root.__str__()

    def __lt__(self, other: Any) -> bool:
        if type(self) is not type(other):
            raise SeretoTypeError("incompatible types for comparison")
        return self.root < other.root

    def __eq__(self, other: Any) -> bool:
        if type(self) is not type(other):
            raise SeretoTypeError("incompatible types for comparison")
        return self.root == other.root

    def __hash__(self) -> int:
        return self.root.__hash__()

    @classmethod
    def from_str(cls, v: str) -> Self:
        """Create a SeretoVersion instance from a string.

        Args:
            v: The string representation of the version, e.g. "1.2.3".

        Returns:
            A validated SeretoVersion instance.
        """
        return cls.model_validate(Version.parse(v))


class VersionVPrefix(Version):
    """A subclass of Version which allows a "v" prefix."""

    @classmethod
    def parse(cls, v: str) -> "Version":  # type: ignore[override]  # ty: ignore[incompatible-method-override]
        """Parse version string to a Version instance.

        Args:
            v: version string with "v" prefix

        Raises:
            ValueError: when version does not start with "v"

        Returns:
            A new Version instance
        """
        if len(v) == 0 or v[0] != "v" or len(v.split(".")) != 2:
            raise ValueError("invalid format: use vMAJOR.MINOR")
        return Version.parse(v[1:], optional_minor_and_patch=True)

    def __str__(self) -> str:
        return f"v{super().__str__()}"


class _VersionVPrefixPydanticAnnotation:
    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        _source_type: Any,
        _handler: Callable[[Any], core_schema.CoreSchema],
    ) -> core_schema.CoreSchema:
        def validate_from_str(value: str) -> Version:
            return VersionVPrefix.parse(value)

        from_str_schema = core_schema.chain_schema(
            [
                core_schema.str_schema(),
                core_schema.no_info_plain_validator_function(validate_from_str),
            ]
        )

        return core_schema.json_or_python_schema(
            json_schema=from_str_schema,
            python_schema=core_schema.union_schema(
                [
                    core_schema.is_instance_schema(Version),
                    from_str_schema,
                ]
            ),
            serialization=core_schema.to_string_ser_schema(),
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls, _core_schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        return handler(core_schema.str_schema())


VersionVPrefixPydanticAnnotation = Annotated[Version, _VersionVPrefixPydanticAnnotation]


@total_ordering
class ProjectVersion(RootModel[VersionVPrefixPydanticAnnotation]):
    model_config = ConfigDict(revalidate_instances="always")

    root: VersionVPrefixPydanticAnnotation

    @field_validator("root", mode="after")
    @classmethod
    def prerelease_build_not_set(cls, v: Version) -> Version:
        if v.prerelease is not None or v.build is not None or v.patch != 0:
            raise ValueError("only major, minor parts are supported")
        return v

    @model_serializer()
    def serialize_model(self) -> str:
        return self.__str__()

    def __lt__(self, other: Any) -> bool:
        if type(self) is not type(other):
            raise SeretoTypeError("incompatible types for comparison")
        return self.root < other.root

    def __eq__(self, other: Any) -> bool:
        if type(self) is not type(other):
            raise SeretoTypeError("incompatible types for comparison")
        return self.root == other.root

    def __hash__(self) -> int:
        return self.root.__hash__()

    def __str__(self) -> str:
        return f"v{self.root.major}.{self.root.minor}"

    @classmethod
    def from_str(cls, v: str) -> Self:
        """Create a ProjectVersion instance from a string.

        Args:
            v: The string representation of the version, e.g. "v2.0".

        Returns:
            A validated ProjectVersion instance.
        """
        return cls.model_validate(VersionVPrefix.parse(v))

    def next_major_version(self) -> "ProjectVersion":
        return ProjectVersion.from_str(f"v{self.root.major + 1}.{self.root.minor}")

    def next_minor_version(self) -> "ProjectVersion":
        return ProjectVersion.from_str(f"v{self.root.major}.{self.root.minor + 1}")

    @property
    def path_suffix(self) -> str:
        return f"_{self.__str__()}" if self.root.major != 1 or self.root.minor != 0 else ""


def validate_version(value: object, expected_type: type[SeretoVersion | ProjectVersion]) -> None:
    """Validate a runtime value without coercing it or its root."""
    # A model built without validation can have a missing or incorrectly typed root.
    if not isinstance(value, expected_type) or not isinstance(getattr(value, "root", None), Version):
        raise SeretoValueError(
            f"invalid {expected_type.__name__}: expected a version model with a semantic-version root"
        )
    try:
        expected_type.model_validate(value.root)
    except ValidationError as exc:
        raise SeretoValueError(f"invalid {expected_type.__name__}\n\n{exc}") from exc
