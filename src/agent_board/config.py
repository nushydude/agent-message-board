"""Strict owner-maintained configuration; never accepted through board tools."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,79}$")]
Text = Annotated[str, StringConstraints(min_length=1, max_length=500)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Actor(StrictModel):
    token: str
    owner: bool = False
    runner_scope: Text = "local-unspecified"
    trust_scope: Text = "manual-local"

    @model_validator(mode="after")
    def safe_token(self):
        if len(self.token) < 32 or not self.token.isascii() or any(c.isspace() for c in self.token):
            raise ValueError("token must be ASCII, no whitespace, at least 32 characters")
        return self


class Project(StrictModel):
    slug: Identifier
    name: Text
    description: str = Field(default="", max_length=2000)
    links: list[Annotated[str, StringConstraints(max_length=2000)]] = Field(default_factory=list)
    default_agent: Identifier | None = None
    grants: dict[Identifier, Literal["owner", "agent", "reader"]]


class Configuration(StrictModel):
    actors: dict[Identifier, Actor]
    projects: list[Project]

    @model_validator(mode="after")
    def coherent(self):
        tokens = [actor.token for actor in self.actors.values()]
        if not tokens or len(tokens) != len(set(tokens)):
            raise ValueError("actors require unique bearer tokens")
        slugs = [p.slug for p in self.projects]
        if len(slugs) != len(set(slugs)):
            raise ValueError("duplicate project slug")
        for p in self.projects:
            if p.grants.keys() - self.actors.keys():
                raise ValueError("grant references unknown actor")
            if p.default_agent is not None and p.grants.get(p.default_agent) != "agent":
                raise ValueError("default must be an assigned agent")
            for actor, role in p.grants.items():
                if role == "owner" and not self.actors[actor].owner:
                    raise ValueError("owner project role requires owner identity")
        return self


def validate_config(config):
    return Configuration.model_validate(config).model_dump()
