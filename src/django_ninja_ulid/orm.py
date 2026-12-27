"""Flat response schemas for python-ulid-django model fields.

Install ``django-ninja-ulid[orm]`` and initialize Django before importing this
module. The package root and ApiULID do not import the optional field library.
"""

from typing import Annotated, Any

try:
    from ulid_django.models import ULIDField
except ModuleNotFoundError as error:
    if error.name != "ulid_django":
        raise
    raise ImportError(
        "Django model integration requires python-ulid-django. "
        "Install django-ninja-ulid[orm] to use django_ninja_ulid.orm."
    ) from error

from django.db import models
from ninja import Schema
from ninja.orm import create_schema
from ninja.schema import DjangoGetter
from pydantic import BeforeValidator, Field, WithJsonSchema, model_validator

from ._types import _ULID_INPUT_SCHEMA, ApiULID

__all__ = ["create_ulid_response_schema", "related_ids"]

# Hand-written schemas can share a Ninja component with a request body.
# Limit the uppercase pattern to the response schemas generated here.
_ResponseULID = Annotated[
    ApiULID,
    WithJsonSchema(
        {**_ULID_INPUT_SCHEMA, "pattern": "^[0-7][0-9A-HJKMNP-TV-Z]{25}$"},
        mode="serialization",
    ),
]


def related_ids(value: Any) -> Any:
    if isinstance(value, models.Manager):
        value = value.all()
        # Only a prefetched queryset already has its results.
        if value._result_cache is None:
            return list(value.values_list("pk", flat=True))
    if isinstance(value, models.QuerySet):
        value = list(value)
    if isinstance(value, (list, tuple)):
        return [item.pk if isinstance(item, models.Model) else item for item in value]
    return value


_RELATED_IDS = BeforeValidator(related_ids)


# A comment, not a docstring: this class must not add an API description.
#
# Ninja turns a Manager into a list of complete model instances before field
# validators run. Set the IDs on its getter first, so that it does not load them.
class _ResponseSchema(Schema):
    @model_validator(mode="before")
    @classmethod
    def _read_related_ids(cls, values: Any) -> Any:
        if isinstance(values, DjangoGetter):
            for name, field in cls.model_fields.items():
                # Subclasses can replace the field or add a Ninja resolver.
                if _RELATED_IDS in field.metadata and not hasattr(cls, f"resolve_{name}"):
                    source = getattr(values._obj, name, None)
                    if isinstance(source, models.Manager):
                        setattr(values, name, related_ids(source))
        return values


def _ulid_target(field: models.Field) -> models.Field:
    if not field.is_relation:
        return field

    if isinstance(field, models.OneToOneField):
        raise ValueError(f"{field.name}: OneToOneField is not supported")
    if isinstance(field, models.ForeignKey):
        # Explicit references to the primary key normalize to ordinary FK metadata.
        if "to_field" in field.deconstruct()[3]:
            raise ValueError(f"{field.name}: to_field references are not supported")
    elif not isinstance(field, models.ManyToManyField):
        raise ValueError(
            f"{field.name}: only forward ForeignKey and ManyToManyField are supported"
        )

    target = field.related_model._meta.pk
    while isinstance(target, models.OneToOneField) and target.remote_field.parent_link:
        target = target.target_field
    if isinstance(target, models.CompositePrimaryKey):
        raise ValueError(f"{field.name}: composite primary keys are not supported")
    return target


def create_ulid_response_schema(
    model: type[models.Model], *, name: str, fields: list[str]
) -> type[Schema]:
    """Create a flat response schema using stored IDs and forward PK relations.

    Selected fields must be non-empty. Non-PK to_field references, reverse
    relations, OneToOneField, and composite primary keys are rejected.
    Request/PATCH defaults, nesting, and other field libraries are unsupported.
    """
    if not fields:
        raise ValueError("fields must be a non-empty list of model field names")
    if isinstance(model._meta.pk, models.CompositePrimaryKey):
        raise ValueError("composite primary keys are not supported")

    overrides = []
    for field_name in fields:
        field = model._meta.get_field(field_name)
        ulid_field = _ulid_target(field)
        if not isinstance(ulid_field, ULIDField):
            continue
        annotation: Any
        if field.many_to_many:
            annotation = Annotated[list[_ResponseULID], _RELATED_IDS]
        else:
            annotation = _ResponseULID | None if field.null else _ResponseULID

        title = str(field.verbose_name)
        if title == title.lower():
            title = title.title()
        overrides.append(
            (
                field_name,
                annotation,
                Field(
                    ...,
                    title=title,
                    description=str(field.help_text) if field.help_text else None,
                    alias=field.attname if field.is_relation else None,
                ),
            )
        )
    return create_schema(
        model, name=name, fields=fields, custom_fields=overrides, base_class=_ResponseSchema
    )
